"""Rank current Binance USD-M candidates for the NexTrade research replay."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from itertools import groupby
import json
import math
from pathlib import Path
from statistics import mean, median
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from app.stress import write_json

BASE = "https://fapi.binance.com"
DAY = 86_400_000
DATA = Path("/app/data")


def get(path, **params):
    url = f"{BASE}/fapi/v1/{path}?{urlencode(params)}"
    for retry in (False, True):
        try:
            with urlopen(url, timeout=15) as response:
                return json.load(response)
        except HTTPError as error:
            if retry or error.code not in {429, 500, 502, 503, 504}:
                raise
        except URLError:
            if retry:
                raise
        sleep(2)


def market_order(spec, mark, budget):
    filters = {item["filterType"]: item for item in spec["filters"]}
    lot_rules = [filters[key] for key in ("LOT_SIZE", "MARKET_LOT_SIZE") if key in filters]
    steps = [Decimal(rule["stepSize"]) for rule in lot_rules if Decimal(rule["stepSize"]) > 0]
    exponent = min(step.as_tuple().exponent for step in steps)
    scale = Decimal(10) ** exponent
    step = scale * math.lcm(*(int(value/scale) for value in steps))
    minimum = max(Decimal(rule["minQty"]) for rule in lot_rules)
    maximum = min((Decimal(rule["maxQty"]) for rule in lot_rules if Decimal(rule["maxQty"]) > 0), default=Decimal("Infinity"))
    min_notional = Decimal(filters.get("MIN_NOTIONAL", {}).get("notional", "0"))
    required_qty = (max(minimum, min_notional/mark)/step).to_integral_value(rounding=ROUND_CEILING)*step
    quantity = (budget/mark/step).to_integral_value(rounding=ROUND_FLOOR)*step
    return dict(eligible=bool(required_qty <= quantity <= maximum and quantity > 0),
                mark=str(mark), min_notional=str(min_notional), quantity_step=str(step),
                quantity=str(quantity), estimated_notional=float(quantity*mark),
                minimum_rounded_notional=float(required_qty*mark))


def metrics(rows, end):
    expected = list(range(end-61*DAY, end, DAY))
    if [r[0] for r in rows] != expected:
        return None
    window = rows[1:]
    closes = [float(r[4]) for r in rows]
    returns = [math.log(b/a) for a,b in zip(closes, closes[1:])]
    signs = [1 if x>0 else -1 if x<0 else 0 for x in returns]
    comparable = [(a,b) for a,b in zip(signs,signs[1:]) if a and b]
    longest = max((sum(1 for _ in group) for sign,group in groupby(signs) if sign), default=0)
    distance = sum(abs(value) for value in returns)
    return dict(range_60d_pct=100*(max(float(r[2]) for r in window)/min(float(r[3]) for r in window)-1),
                average_daily_range_pct=mean(100*(float(r[2])-float(r[3]))/float(r[1]) for r in window),
                reversal_rate_pct=100*sum(a!=b for a,b in comparable)/len(comparable) if comparable else 0,
                longest_same_direction_days=longest,
                net_trend_efficiency_pct=100*abs(sum(returns))/distance if distance else 0,
                max_abs_6d_return_pct=100*max(abs(b/a-1) for a,b in zip(closes,closes[6:])),
                median_daily_turnover=median(float(r[7]) for r in window))


def points(m):
    return dict(reversals=30*min(m["reversal_rate_pct"]/65,1),
                range=20*min(m["range_60d_pct"]/80,1),
                low_directionality=20*(1-m["net_trend_efficiency_pct"]/100),
                short_streaks=15*max(0,1-m["longest_same_direction_days"]/10),
                liquidity=10*min(max(math.log10(max(1,m["median_daily_turnover"]))-6,0)/3,1),
                lower_funding=5*max(0,1-m["average_abs_funding_daily_pct"]/0.15))


def report_fit_score(m, candles=None):
    """Approximate the external report's volatility suitability score.

    The report appears to reward reversals inside a usable volatility band and
    penalize extreme range, daily movement, trend persistence, and six-day
    moves.  The thresholds are explicit so the profile can be backtested and
    tuned without changing the baseline scorer.
    """
    def fit(value, floor, span):
        return max(0.0, min(1.0, 1.0 - max(0.0, value - floor) / span))

    range_fit = fit(m["range_60d_pct"], 80.0, 160.0)
    daily_fit = fit(m["average_daily_range_pct"], 8.0, 12.0)
    return sum((
        25.0 * min(m["reversal_rate_pct"] / 65.0, 1.0),
        20.0 * (0.6 * range_fit + 0.4 * daily_fit),
        15.0 * (1.0 - m["net_trend_efficiency_pct"] / 100.0),
        15.0 * fit(m["max_abs_6d_return_pct"], 20.0, 50.0),
        10.0 * max(0.0, 1.0 - m["longest_same_direction_days"] / 10.0),
        10.0 * min(max(math.log10(max(1.0, m["median_daily_turnover"])) - 6.0, 0.0) / 3.0, 1.0),
        5.0 * max(0.0, 1.0 - m["average_abs_funding_daily_pct"] / 0.15),
    ))


def alternative_score(m, candles, profile):
    if profile == "report_fit":
        return report_fit_score(m, candles)
    wicks = sorted(100 * max(float(row[2]) - max(float(row[1]), float(row[4])),
                             min(float(row[1]), float(row[4])) - float(row[3])) / float(row[1])
                   for row in candles)
    m['daily_wick_p90_pct'] = wicks[53]
    original = points(m)
    quality = dict(reversals=original['reversals']/30, range=original['range']/20,
                   daily_range=min(m['average_daily_range_pct']/8, 1),
                   trend=original['low_directionality']/20, streak=original['short_streaks']/15,
                   six_day=max(0, 1-m['max_abs_6d_return_pct']/40),
                   wick=max(0, 1-m['daily_wick_p90_pct']/12),
                   liquidity=original['liquidity']/10, funding=original['lower_funding']/5)
    weights = (35, 5, 15, 10, 10, 10, 10, 3, 2) if profile == 'reversal' else (20, 10, 10, 15, 10, 15, 10, 5, 5)
    return sum(value * weight for value, weight in zip(quality.values(), weights))


def funding_rows(symbol, start, end):
    rows=[]
    while start<end:
        page=get("fundingRate",symbol=symbol,startTime=start,endTime=end-1,limit=1000)
        if not page:
            break
        rows.extend(page)
        new_start=int(page[-1]["fundingTime"])+1
        if new_start<=start:
            raise ValueError(f"Funding cursor did not advance for {symbol}")
        if len(page)<1000:
            break
        start=new_start
    return rows


def scan_one(entry, end, budget, leverage, tiers):
    spec,ticker,mark_row=entry
    symbol=spec["symbol"]
    mark=Decimal(mark_row["markPrice"])
    order=market_order(spec,mark,budget)
    result=dict(symbol=symbol, turnover_24h=float(ticker["quoteVolume"]), order=order)
    if not order["eligible"]:
        return dict(result,status="minimum_order")
    brackets=tiers.get(symbol)
    eligible=[tier for tier in brackets or () if Decimal(str(tier["notionalFloor"])) <= budget < Decimal(str(tier["notionalCap"]))]
    result["account_leverage_verified"]=bool(eligible and int(eligible[0]["initialLeverage"])>=leverage)
    if brackets is not None and not result["account_leverage_verified"]:
        return dict(result,status="unsupported_leverage")
    try:
        daily=get("klines",symbol=symbol,interval="1d",startTime=end-61*DAY,endTime=end-1,limit=61)
        m=metrics(daily,end)
        if m is None:
            return dict(result,status="insufficient_daily_history")
        funding=funding_rows(symbol,end-60*DAY,end)
        if not funding:
            return dict(result,status="incomplete_funding_history")
        rates=[float(row["fundingRate"]) for row in funding]
        interest=get("openInterest",symbol=symbol)
        m.update(funding_settlements_60d=len(rates), average_abs_funding_daily_pct=100*sum(map(abs,rates))/60,
                 signed_funding_daily_pct=100*sum(rates)/60, open_interest_usdt=float(Decimal(interest["openInterest"])*mark),
                 last_funding_rate_pct=100*float(mark_row["lastFundingRate"]))
        p=points(m)
        return dict(result,status="ranked",metrics=m,points=p,score=round(sum(p.values()),2))
    except (HTTPError,URLError,TimeoutError) as error:
        return dict(result,status="data_request_failed",error=getattr(error,"code",type(error).__name__))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--limit",type=int,default=40,help="Number of highest-turnover active contracts to check")
    parser.add_argument("--config",type=Path,default=DATA/"survival-configs/survival-side200.json")
    args=parser.parse_args()
    if args.limit<4:
        parser.error("--limit must be at least four")
    config=json.loads(args.config.read_text())
    leverage=config["leverage"]
    margin=max(config["long_first_margin"],config["short_first_margin"])
    budget=min(Decimal(str(margin))*Decimal(str(leverage))*Decimal(str(config["safety_multiplier"])),
               Decimal(str(config["max_notional_per_side"])))
    tiers=json.loads((DATA/"binance-margin-tiers.json").read_text())
    tier_file=DATA/"binance-usdt-candidate-tiers.json"
    if tier_file.is_file():
        scoped=json.loads(tier_file.read_text())
        tiers["brackets"].update(scoped["brackets"])
        tiers["checked_at"]=scoped["checked_at"]
    now=int(get("time")["serverTime"])
    end=now//DAY*DAY
    instruments={row["symbol"]:row for row in get("exchangeInfo")["symbols"]
                 if (row["status"],row["quoteAsset"],row["marginAsset"])==("TRADING","USDT","USDT")}
    groups = {
        "crypto_usdt": {s for s,row in instruments.items() if (row["underlyingType"],row["contractType"])==("COIN","PERPETUAL")},
        "equity_usdt": {s for s,row in instruments.items() if (row["underlyingType"],row["contractType"])==("EQUITY","TRADIFI_PERPETUAL")},
    }
    marks={row["symbol"]:row for row in get("premiumIndex")}
    tickers={row["symbol"]:row for row in get("ticker/24hr") if row["symbol"] in instruments and row["symbol"] in marks}
    report=dict(scan_at=datetime.fromtimestamp(now/1000,timezone.utc).isoformat(),
                daily_window_end=datetime.fromtimestamp(end/1000,timezone.utc).isoformat(),config=str(args.config),
                first_order_target=float(budget),leverage=leverage,tiers_checked_at=tiers["checked_at"],
                methodology="Completed UTC daily futures candles. Heuristic score. Candidate pool prefiltered by 24h turnover per group.",
                groups={})
    for group,symbols in groups.items():
        names=sorted(symbols.intersection(tickers),key=lambda name:(-float(tickers[name]["quoteVolume"]),name))[:args.limit]
        watch=("BTCUSDT","ETHUSDT","SOLUSDT","HYPEUSDT") if group=="crypto_usdt" else ("SQQQUSDT","SPCXUSDT","ARMUSDT","NOKUSDT","LITEUSDT")
        names += [symbol for symbol in watch if symbol in symbols and symbol in tickers and symbol not in names]
        with ThreadPoolExecutor(max_workers=4) as pool:
            items=list(pool.map(lambda symbol:scan_one((instruments[symbol],tickers[symbol],marks[symbol]),
                                                     end,budget,leverage,tiers["brackets"]),names))
        ranked=sorted((row for row in items if row["status"]=="ranked"),key=lambda row:(-row["score"],row["symbol"]))
        report["groups"][group]=dict(active=len(symbols),checked=len(items),ranked=ranked,
                                     excluded=[row for row in items if row["status"]!="ranked"],
                                     watch_not_listed=[symbol for symbol in watch if symbol not in symbols])
        print(f"{group}: {len(symbols)} active, {len(items)} checked, {len(ranked)} ranked; target={budget} USDT")
        for row in ranked[:5]:
            print(row["symbol"],row["score"],"leverage verified",row["account_leverage_verified"],
                  "notional",round(row["order"]["estimated_notional"],2))
    output=DATA/"binance-symbol-selection.json"
    if not any(group["ranked"] for group in report["groups"].values()):
        raise RuntimeError("No contracts met the scan requirements")
    write_json(output,report)
    print(f"Saved {output}")


if __name__=="__main__":
    main()

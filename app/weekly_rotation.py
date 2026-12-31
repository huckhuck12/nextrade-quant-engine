"""Point-in-time weekly ranking and continuous portfolio comparison."""
import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

from app.replay import exchange_info, main as replay
from app.select_binance import DAY, funding_rows, get, market_order, metrics, points
from app.stress import write_json

DATA=Path("/app/data")
FIXED=("BTCUSDT","ETHUSDT","SOLUSDT","HYPEUSDT")
DEFAULT_POOL=(*FIXED,"UNIUSDT","NEARUSDT","ADAUSDT")
POOL=DEFAULT_POOL
EXCLUDED_BASE_ASSETS=frozenset({"USDT", "USDC", "BUSD", "FDUSD", "TUSD", "DAI", "USDP"})
START=datetime(2026,8,31,tzinfo=timezone.utc)
END=datetime(2026,12,24,tzinfo=timezone.utc)


def all_usdt_perpetuals(market):
    """Return every currently tradable USDT-margined perpetual contract."""
    return tuple(sorted(
        symbol for symbol, spec in market.items()
        if spec.get("status") == "TRADING"
        and (spec.get("contractType") == "PERPETUAL"
             or (spec.get("contractType") == "TRADIFI_PERPETUAL"
                 and spec.get("underlyingType") == "EQUITY"))
        and spec.get("quoteAsset") == "USDT"
        and spec.get("marginAsset") == "USDT"
        and spec.get("baseAsset") not in EXCLUDED_BASE_ASSETS
    ))


def configured_pool(config, market):
    if config.get("paper", {}).get("candidate_pool") == "all_usdt_perpetuals":
        return all_usdt_perpetuals(market)
    return DEFAULT_POOL


def inputs(symbols, window_start, window_end):
    start=int(window_start.timestamp()*1000)-61*DAY
    end=int(window_end.timestamp()*1000)
    result={}
    for s in symbols:
        bars=get("klines",symbol=s,interval="1d",startTime=start,endTime=end-1,limit=500)
        rates=funding_rows(s,start,end)
        result[s]=(bars,rates)
    return result


def fits_first_add(spec, price, config, equity):
    """Check one new direction on an empty account at the ranking price."""
    from app.sizing import Sizing

    sizing = config.get("sizing", {})
    risk = config["risk"]
    if equity <= 0 or config["max_adds"] < 1 or config["max_online_legs"] < 2:
        return False

    def limit(key, fixed):
        ratio = Sizing.ratio(sizing, key)
        return Decimal(str(equity * ratio if ratio is not None else fixed))

    cap = limit("side_cap", config["max_notional_per_side"])
    gross = limit("gross_exposure", risk["gross_exposure_limit"])
    net = limit("net_exposure", risk["net_exposure_limit"])
    mode = config["add_multiplier_mode"]
    multiplier = config["add_multiplier"] if mode == "fixed" else config[mode + "_sequence"][0]
    for side in ("long", "short"):
        margin = limit("first_margin", config[side + "_first_margin"])
        target = min(cap, margin * Decimal(str(config["leverage"])) * Decimal(str(config["safety_multiplier"])))
        first = market_order(spec, price, target)
        if not first["eligible"]:
            return False
        cost = Decimal(first["quantity"]) * price
        add = market_order(spec, price, min(cap - cost, cost * Decimal(str(multiplier))))
        if not add["eligible"] or cost + Decimal(add["quantity"]) * price > min(gross, net):
            return False
    return True


def rank(cutoff, market, data, config, score=None, *, first_add_equity=None, order_prices=None):
    now=int(cutoff.timestamp()*1000)
    target=Decimal(str(config["long_first_margin"]*config["leverage"]*config["safety_multiplier"]))
    result=[]
    for symbol,(bars,rates) in data.items():
        rows=[r for r in bars if now-61*DAY<=r[0] and r[6]<now]
        m=metrics(rows,now)
        if m is None:
            continue
        fee_rates=[r for r in rates if now-60*DAY<=int(r["fundingTime"])<now]
        if not fee_rates:
            continue
        price = Decimal(rows[-1][4])
        if first_add_equity is not None:
            if order_prices is not None:
                price = Decimal(str(order_prices[symbol]))
            if not fits_first_add(market[symbol], price, config, first_add_equity):
                continue
        elif not market_order(market[symbol], price, target)["eligible"]:
            continue
        m["average_abs_funding_daily_pct"]=100*sum(abs(float(r["fundingRate"])) for r in fee_rates)/60
        value = sum(points(m).values()) if score is None else score(m, rows[-60:])
        result.append(dict(symbol=symbol,score=round(value,2),metrics=m))
    return sorted(result,key=lambda row:(-row["score"],row["symbol"]))


def summary(report, starts):
    a=report["cross_margin_audit"]
    weeks=report["weekly_equity"]
    for week,row in weeks.items():
        row["traded_symbols"]=[]
        row["return_pct"]=100*(row["last_equity"]/row["open_equity"]-1) if row["open_equity"]>0 else None
        begin=int(datetime.fromisoformat(week+"T00:00:00+00:00").timestamp())*10**9
        end=begin+7*DAY*1_000_000
        for symbol,info in report["symbols"].items():
            if any(begin<t<=end for t in info["entry_times_ns"]):
                row["traded_symbols"].append(symbol)
    assert set(weeks)=={t["start"][:10] for t in starts}
    return dict(equity=a["final_equity"], drawdown_pct=a["max_drawdown_pct"],
                minimum_headroom=a["minimum_maintenance_headroom"], historical_breach_hours=a["maintenance_breach_hours"],
                adverse_hour_min_headroom=a["adverse_hour_min_headroom"], adverse_hours_bound=a["adverse_hour_breach_upper_bound_count"],
                worst_common_40_shock_headroom=min(a["common_shock_min_headroom"].values()),
                worst_independent_30_shock_headroom=a["independent_30pct_shock_headroom"],
                fees=report["total_trade_fees"],funding=report["funding_net"],
                fee_reference_symbols=report["fee_reference_symbols"],portfolio_stop=report["stop_loss"]["portfolio_trigger"],
                weeks=weeks,fills={symbol:len(info["entry_times_ns"]) for symbol,info in report["symbols"].items()},
                slot_blocks=sum(info["rotation_blocks"].get("no_slot",0) for info in report["symbols"].values()))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--prior",action="store_true")
    args=parser.parse_args()
    if args.prior:
        start=datetime(2026,5,11,tzinfo=timezone.utc)
        end=START
        suffix="-prior"
        limits=(1,4,5)
    else:
        start,end=START,END
        suffix=""
        limits=range(1,len(POOL)+1)
    config_path=DATA/"survival-configs/survival-side200.json"
    config=json.loads(config_path.read_text())
    market=exchange_info()
    for symbol in POOL:
        spec=market[symbol]
        if (spec["underlyingType"],spec["contractType"],spec["quoteAsset"],spec["marginAsset"])!=("COIN","PERPETUAL","USDT","USDT"):
            raise ValueError(f"Unexpected contract classification: {symbol}")
    historical=inputs(POOL,start,end)
    weeks=[]
    date=start
    while date<end:
        ranked=rank(date,market,historical,config)
        if len(ranked)<4:
            raise RuntimeError(f"Only {len(ranked)} eligible contracts for {date.isoformat()}")
        weeks.append(dict(start=date.isoformat(),symbols=[row["symbol"] for row in ranked[:4]],ranking=ranked))
        date+=timedelta(days=7)
    static=[dict(start=row["start"],symbols=list(FIXED)) for row in weeks]
    window_path=DATA/f"weekly-aug-dec{suffix}.json"
    write_json(window_path,dict(start=start.isoformat(),end_exclusive=end.isoformat()))
    results={}
    schedules=[("fixed",4,static)]
    for limit in limits:
        schedule=[dict(start=week["start"],symbols=[r["symbol"] for r in week["ranking"][:limit]]) for week in weeks]
        schedules.append((f"rotation-{limit}",limit,schedule))
    for name,limit,schedule in schedules:
        schedule_path=DATA/f"weekly-{name}{suffix}.json"
        write_json(schedule_path,dict(max_symbols=limit,weeks=schedule))
        report=replay(["--window",str(window_path),"--config",str(config_path),"--schedule",str(schedule_path),
                       "--fee-reference","BTCUSDT","--stress"])
        result=summary(report,weeks)
        result["max_symbols"]=limit
        result["peak_active_symbols"]=max(week["peak_active_symbols"] for week in result["weeks"].values())
        if result["peak_active_symbols"]>limit:
            raise RuntimeError(f"Exceeded shared symbol slots for {name}")
        result["selected_weeks"]=schedule
        results[name]=result
        print("WEEKLY_CASE",name,result["equity"],result["drawdown_pct"],flush=True)
    write_json(DATA/f"binance-weekly-rotation-comparison{suffix}.json",
               dict(window=dict(start=start.isoformat(),end_exclusive=end.isoformat()),candidate_pool=POOL,
                    candidate_pool_limitation="Contemporary shortlist and contract rules; historical scoring uses cutoff-only public data.",
                    ranked_weeks=weeks,comparison=results))
    print(f"WEEKLY_COMPARISON_DONE weeks={len(weeks)}")


if __name__=="__main__":
    main()

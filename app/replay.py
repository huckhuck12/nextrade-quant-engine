"""Replay the same four-symbol Binance window through NautilusTrader."""
import argparse
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
import json
from pathlib import Path
from urllib.request import urlopen

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Money

from app.baseline import candles
from app.replay_costs import ReplayAccount, account_fees, funding_history
from app.replay_margin import CrossMarginAudit
from app.replay_minute import MinuteRisk
from app.weekly_universe import WeeklyUniverse
from app.replay_exposure import PortfolioExposure
from app.replay_strategy import NexTradeReplayStrategy
from backtest import load_config

BAR_INTERVALS = {5: "5-MINUTE", 15: "15-MINUTE", 60: "1-HOUR"}


def trading_bar_type(instrument, minutes):
    return BarType.from_str(f"{instrument.id}-{BAR_INTERVALS[minutes]}-LAST-EXTERNAL")


def make_instrument(info, rules, fees):
    filters = {item["filterType"]: item for item in info["filters"]}
    lot = filters["LOT_SIZE"]
    price = filters["PRICE_FILTER"]
    tick = Decimal(price["tickSize"]).normalize()
    step = Decimal(lot["stepSize"]).normalize()
    return CryptoPerpetual.from_dict({
        "id": f'{info["symbol"]}-PERP.BINANCE', "raw_symbol": info["symbol"],
        "base_currency": info["baseAsset"], "quote_currency": "USDT", "settlement_currency": "USDT",
        "is_inverse": False, "price_precision": max(0, -tick.as_tuple().exponent),
        "size_precision": max(0, -step.as_tuple().exponent), "price_increment": format(tick, "f"),
        "size_increment": format(step, "f"), "multiplier": "1", "lot_size": None,
        "max_quantity": lot["maxQty"], "min_quantity": lot["minQty"], "max_notional": None,
        "min_notional": f'{filters["MIN_NOTIONAL"]["notional"]} USDT',
        "max_price": price["maxPrice"], "min_price": price["minPrice"],
        "margin_init": str(Decimal(1) / Decimal(str(rules.leverage))),
        "margin_maint": str(rules.maintenance_margin_rate),
        "maker_fee": fees["maker"], "taker_fee": fees["taker"],
        "ts_event": 0, "ts_init": 0, "info": None,
    })


@lru_cache(maxsize=1)
def exchange_info():
    with urlopen("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=30) as response:
        return {item["symbol"]: item for item in json.load(response)["symbols"]}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, help="Full NexTrade strategy configuration")
    parser.add_argument("--window", type=Path)
    parser.add_argument("--stress", action="store_true")
    parser.add_argument("--minute-window", type=Path)
    parser.add_argument("--minute-only-stop", action="store_true")
    parser.add_argument("--schedule", type=Path)
    parser.add_argument("--startup-event", type=Path,
                        help="Saved paper startup event for immediate entry alignment")
    parser.add_argument("--fee-reference")
    args = parser.parse_args(argv)
    baseline = json.loads(Path("/app/data/binance-portfolio-60d.json").read_text())
    if args.window is not None:
        window = json.loads(args.window.read_text())
        for key in ("start", "end_exclusive"):
            baseline[key] = window[key]
    schedule=WeeklyUniverse(args.schedule) if args.schedule is not None else None
    if schedule is not None:
        baseline["symbols"]=schedule.symbols
    if args.config is not None:
        baseline["config"] = json.loads(args.config.read_text())
    portfolio_risk = baseline["config"].get("risk", {})
    exposure = PortfolioExposure(portfolio_risk.get("gross_exposure_limit"), portfolio_risk.get("net_exposure_limit"))
    stop_limit = float(portfolio_risk["max_drawdown_pct"]) if portfolio_risk.get("portfolio_stop_enabled", False) else None
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as directory:
        path = Path(directory) / "config.json"
        path.write_text(json.dumps(baseline["config"]))
        rules = load_config(path)
    start = int(datetime.fromisoformat(baseline["start"]).timestamp())
    end = int(datetime.fromisoformat(baseline["end_exclusive"]).timestamp())
    startup_event = json.loads(args.startup_event.read_text()) if args.startup_event else None
    if startup_event is not None:
        startup_ms = int(startup_event["ms"])
        if not start * 1000 < startup_ms < end * 1000:
            raise ValueError("Startup event must fall inside the replay window")
        if "trades" not in startup_event:
            raise ValueError("Startup event must contain startup trade prices")
    warmup = start - baseline["warmup_days"] * 86400
    minute = MinuteRisk(args.minute_window, stop_limit) if args.minute_window else None
    if args.minute_only_stop and minute is None:
        raise ValueError("--minute-only-stop requires a minute window")
    if minute is not None and not start * 1000 <= minute.start < minute.end == end * 1000:
        raise ValueError("The minute window must end at replay end and begin within the replay")
    minutes = int(rules.trend_timeframe_minutes) if baseline["config"].get("timeframe_preset") else int(rules.timeframe_minutes)
    if minutes not in BAR_INTERVALS:
        raise ValueError("Unsupported replay interval")
    sample_minutes = int(portfolio_risk.get("sample_minutes", minutes))
    if sample_minutes not in BAR_INTERVALS or sample_minutes > minutes or (minute is not None and sample_minutes != minutes):
        raise ValueError("Unsupported risk sampling configuration")
    specs = exchange_info()
    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR")))
    venue = Venue("BINANCE")
    fees, fee_checked_at, fee_proxies = account_fees(baseline["symbols"], args.fee_reference)
    margin_audit = CrossMarginAudit(rules.initial_cash, rules.leverage, start * 1000, end * 1000, baseline["symbols"], stress=args.stress, minutes=sample_minutes, stop_drawdown_pct=None if args.minute_only_stop else stop_limit,
                                   take_profit_equity=portfolio_risk.get("account_take_profit_equity"),
                                   take_profit_min_withdrawn=portfolio_risk.get("account_take_profit_min_withdrawn", 0))
    margin_audit.stop_on_maintenance = bool(portfolio_risk.get("stop_on_maintenance", False))
    ledger = ReplayAccount(rules.initial_cash, margin_audit)
    ledger.minute_risk = minute
    funding_events = []
    try:
        engine.add_venue(venue=venue, oms_type=OmsType.HEDGING, account_type=AccountType.MARGIN,
                         base_currency=USDT, starting_balances=[Money(rules.initial_cash, USDT)],
                         default_leverage=Decimal(str(rules.leverage)), modules=[ledger])
        strategies = {}
        settlement = {}
        replay_bars = []
        startup_bars = []
        startup_prices = {symbol: startup_event_price for symbol, startup_event_price in startup_event.get("trades", [])} if startup_event else {}
        for number, symbol in enumerate(baseline["symbols"], 1):
            instrument = make_instrument(specs[symbol], rules, fees[symbol])
            funding_events.extend(funding_history(symbol, start * 1000, end * 1000))
            engine.add_instrument(instrument)
            bar_type = trading_bar_type(instrument, minutes)
            rows = candles(symbol, warmup * 1000, end * 1000, minutes)
            bars = []
            for row in rows:
                prices = [instrument.make_price(float(value)) for value in row[1:5]]
                stamp = (row[6] + 1) * 1_000_000
                bars.append(Bar(bar_type, *prices, instrument.make_qty(float(row[5])), stamp, stamp))
            settlement[symbol] = float(rows[-1][4])
            strategy = NexTradeReplayStrategy(instrument, bar_type, rules, start * 10**9, f"{number:03}", margin_audit, exposure)
            if startup_event is not None:
                strategy.protection_bar = BarType.from_str(f"{instrument.id}-1-SECOND-LAST-EXTERNAL")
                strategy.startup_entry = True
                strategy.startup_symbols = set(startup_event.get("symbols", schedule.symbols if schedule else []))
                price = startup_prices.get(symbol, rows[0][1] if rows else None)
                if price is None:
                    raise ValueError(f"Missing startup price for {symbol}")
                startup_price = instrument.make_price(float(price))
                stamp = startup_ms * 1_000_000
                audit_price = Decimal(str(startup_price))
                margin_audit.marks[symbol][stamp] = (audit_price, audit_price, audit_price)
                startup_bars.append(Bar(strategy.protection_bar, startup_price, startup_price,
                                        startup_price, startup_price, instrument.make_qty(1), stamp, stamp))
            minute_bars = []
            if minute is not None:
                strategy.minute_bar_type, minute_bars = minute.bar_data(symbol, instrument)
            if sample_minutes < minutes:
                strategy.minute_bar_type = trading_bar_type(instrument, sample_minutes)
                for row in candles(symbol, start * 1000, end * 1000, sample_minutes):
                    if (row[6] + 1) % (minutes * 60000) == 0:
                        continue
                    prices = [instrument.make_price(float(value)) for value in row[1:5]]
                    stamp = (row[6] + 1) * 1_000_000
                    minute_bars.append(Bar(strategy.minute_bar_type, *prices, instrument.make_qty(float(row[5])), stamp, stamp))
            replay_bars.extend(minute_bars + bars)
            strategy.weekly_universe = schedule
            engine.add_strategy(strategy)
            strategies[symbol] = strategy
        engine.add_data(startup_bars + replay_bars)
        ledger.strategies = strategies
        if baseline["config"].get("sizing"):
            from app.sizing import Sizing
            ledger.sizing = Sizing(rules, baseline["config"]["sizing"], exposure)
            ledger.sizing.update(strategies, rules.initial_cash)
            ledger.by_symbol = {st.instrument.id: symbol for symbol, st in strategies.items()}
        exposure.strategies = strategies
        if schedule is not None:
            schedule.strategies = strategies
        ledger.events.extend(sorted(funding_events))
        engine.run()
        ledger.sample_equity()
        if minute is not None:
            minute.before_timestamp(end * 10**9 + 1, ledger.exchange, margin_audit, strategies)
        expected_samples = (end - start) // (sample_minutes * 60) + int(startup_event is not None)
        if margin_audit.hours != expected_samples:
            raise RuntimeError("Incomplete cross-margin sampling")
        if ledger.events or sum(ledger.processed.values()) != len(funding_events):
            raise RuntimeError("Historical funding was not fully applied")
        details = {}
        for symbol, strategy in strategies.items():
            strategy.verify_positions()
            details[symbol] = dict(fills=dict(strategy.fills), completed=dict(strategy.orders_completed),
                                   below_minimum=dict(strategy.below_minimum), rejections=dict(strategy.rejections),
                                   overlap_bars=strategy.overlap_bars,
                                   funding_net=float(ledger.funding[symbol]),
                                   funding_events=ledger.processed[symbol],
                                   complete_cycles=len(strategy.closed_cycles),
                                   rotation_blocks=dict(strategy.rotation_blocks),
                                   entry_times_ns=strategy.first_fill_times,
                                   blocked_exposure=dict(strategy.blocked_exposure),
                                   stop_fill_timestamps_ns=strategy.stop_fill_timestamps,
                                   layer_pnl=round(strategy.layer_pnl, 8), fees=round(strategy.fees, 8),
                                   open_sizes={side: position.amount for side, position in strategy.sides.items()},
                                   layer_unrealized=sum(p.unrealized_profit(settlement[symbol]) for p in strategy.sides.values()))
        if args.config is None and args.window is None:
            for kind in ("entry", "add", "aggregate_tp", "burn"):
                assert any(row["fills"].get(kind, 0) for row in details.values()), f"No fills exercised: {kind}"
            assert any(row["overlap_bars"] for row in details.values()), "No overlap exercised"
        balance = engine.cache.account_for_venue(venue).balance_total(USDT)
        report = dict(engine="NautilusTrader backtest", start=baseline["start"], end_exclusive=baseline["end_exclusive"],
                      initial_cash=rules.initial_cash, leverage=rules.leverage,
                      final_wallet_balance=float(balance.as_decimal()),
                      final_equity=round(ledger.equity, 8), minimum_equity=round(ledger.minimum, 8),
                      max_drawdown_pct=round(100 * ledger.max_drawdown, 8),
                      max_drawdown_u=round(ledger.max_drawdown_u, 8),
                      total_trade_fees=round(sum(row["fees"] for row in details.values()), 8),
                      funding_mode="historical Binance rates and mark prices, before matching at settlement",
                      funding_events=sum(ledger.processed.values()),
                      funding_paid=float(sum(ledger.paid.values())), funding_received=float(sum(ledger.received.values())),
                      funding_net=float(sum(ledger.funding.values())),
                      fee_snapshot_at=fee_checked_at, account_commission_rates=fees,
                      signal_fill_assumption="closed bar with simulated OHLC execution", symbols=details)
        cycles = [pnl for strategy in strategies.values() for pnl in strategy.closed_cycles]
        wins = [pnl for pnl in cycles if pnl > 0]
        losses = [pnl for pnl in cycles if pnl < 0]
        report.update(completed_cycles=len(cycles), winning_cycles=len(wins), losing_cycles=len(losses),
                      win_rate_pct=round(100 * len(wins) / len(cycles), 6) if cycles else None,
                      payoff_ratio=round((sum(wins) / len(wins)) / (-sum(losses) / len(losses)), 6)
                      if wins and losses else None)
        report["open_cycles"] = sum(bool(p.legs) for s in strategies.values() for p in s.sides.values())
        report["cross_margin_audit"] = margin_audit.report()
        report["sample_minutes"] = sample_minutes
        report["trade_minutes"] = minutes
        if ledger.sizing is not None:
            report["withdrawals"] = ledger.sizing.payouts
            report["sizing"] = baseline["config"]["sizing"]
        report["weekly_equity"] = margin_audit.weekly
        report["fee_reference_symbols"] = fee_proxies
        if schedule is not None:
            report["weekly_schedule"]=str(args.schedule)
        if minute is not None:
            report["minute_risk"] = minute.report()
            report["minute_only_stop"] = args.minute_only_stop
        report["exposure_limits"] = dict(gross=exposure.gross_limit, net=exposure.net_limit,
                                         per_side=rules.max_notional_per_side)
        report["stop_loss"] = dict(position_enabled=rules.stop_loss_enabled,
                                   position_loss_pct=rules.stop_loss_pct,
                                   portfolio_drawdown_pct=stop_limit,
                                   portfolio_trigger=margin_audit.portfolio_stop,
                                   portfolio_stop_fills=sum(s.fills["portfolio_stop"] for s in strategies.values()),
                                   position_stop_fills=sum(s.fills["position_stop"] for s in strategies.values()))
        suffix = f"-{args.config.stem}" if args.config else ""
        prefix = f"stress-{args.window.stem}" if args.window else "nautilus-portfolio-60d-costs"
        if schedule is not None:
            suffix += f"-{args.schedule.stem}"
        if minute is not None:
            suffix += "-minute-only" if args.minute_only_stop else "-minute"
        output = Path(f"/app/data/{prefix}{suffix}.json")
        staged = output.with_suffix(".tmp")
        staged.write_text(json.dumps(report, indent=2) + "\n")
        staged.replace(output)
        for symbol, row in details.items():
            print(symbol, row["fills"], "overlap_bars", row["overlap_bars"], "rejections", sum(row["rejections"].values()))
        print(f"WALLET={report['final_wallet_balance']} report={output}")
        return report
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()

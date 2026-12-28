"""Shared-wallet multi-symbol backtest."""

from __future__ import annotations

import json
import argparse
import csv
from datetime import datetime
from pathlib import Path

from backtest import aggregate_closes, load_closes, load_config, normalize_notional
from core import Leg, Position, add_notional, add_trigger, burn_amount, burn_position, entry_signal, first_order_notional, take_profit_trigger


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suffix", default="_h2_2026")
    parser.add_argument("--trade-start", default=None)
    args = parser.parse_args()
    trade_start = datetime.fromisoformat(args.trade_start) if args.trade_start else None
    config = load_config(Path("artifacts/config_1h4h_500u.json"))
    paths = {
        "BTCUSDT": Path(f"data/BTCUSDT_bybit_1h_native{args.suffix}.csv"),
        "ETHUSDT": Path(f"data/ETHUSDT_bybit_1h_native{args.suffix}.csv"),
        "SOLUSDT": Path(f"data/SOLUSDT_bybit_1h_native{args.suffix}.csv"),
        "HYPEUSDT": Path(f"data/HYPEUSDT_bybit_1h_native{args.suffix}.csv"),
    }
    closes = {symbol: load_closes(path) for symbol, path in paths.items()}
    with paths["BTCUSDT"].open(encoding="utf-8-sig", newline="") as handle:
        timestamps = [datetime.fromisoformat(row["timestamp"]) for row in csv.DictReader(handle)]
    bars = min(len(values) for values in closes.values())
    positions = {symbol: {"long": None, "short": None} for symbol in paths}
    realized = 0.0
    fees = 0.0
    funding = 0.0
    worst_open = 0.0
    equity = []
    entries = adds = exits = burns = liquidations = 0
    for index in range(bars):
        if trade_start is not None and timestamps[index] < trade_start:
            continue
        for symbol, series in closes.items():
            price = series[index]
            prefix = series[:index]
            factor = max(1, config.filter_timeframe_minutes // config.trend_timeframe_minutes)
            filter_closes = aggregate_closes(prefix, factor) if factor > 1 else prefix
            signal = entry_signal(prefix, config, filter_closes) if prefix else 0
            for side, direction in (("long", 1), ("short", -1)):
                position = positions[symbol][side]
                if position is None and signal == direction:
                    notional = normalize_notional(first_order_notional(side, config), price, config)
                    if notional:
                        position = Position(side, [Leg(side, price, notional / price, "first")])
                        positions[symbol][side] = position
                        entries += 1
                        fees += notional * config.trading_fee_rate
                    continue
                if position is None or not position.legs:
                    positions[symbol][side] = None
                    continue
                position.update_exit_state(price, config)
                reason = None
                if position.stop_loss_trigger(price, config):
                    reason = "stop_loss"
                elif position.trailing_trigger(price, config):
                    reason = "trailing_stop"
                elif take_profit_trigger(position, price, config):
                    reason = "take_profit"
                if reason:
                    before = position.notional
                    if reason == "take_profit" and config.take_profit_mode == "aggregate" and config.aggregate_close_mode == "partial":
                        realized += position.aggregate_close(price, config.aggregate_first_order_ratio)
                        fees += (before - position.notional) * config.trading_fee_rate
                    else:
                        realized += position.unrealized_profit(price)
                        fees += before * config.trading_fee_rate
                        positions[symbol][side] = None
                    exits += 1
                    burn_budget = burn_amount(position.unrealized_profit(price), config)
                    opposite = "short" if side == "long" else "long"
                    opposite_position = positions[symbol][opposite]
                    if burn_budget and opposite_position:
                        burn_budget = burn_amount(position.unrealized_profit(price), config, opposite_position.notional)
                        realized += burn_position(opposite_position, price, burn_budget)
                        fees += burn_budget * config.trading_fee_rate
                        burns += 1
                    if not position.legs:
                        positions[symbol][side] = None
                elif add_trigger(position, price, config) and len(position.legs) < config.max_online_legs:
                    if index and config.anti_cascade_enabled and abs(price / series[index - 1] - 1) * 100 >= config.anti_cascade_bar_move_pct:
                        continue
                    notional = min(add_notional(position, config), config.max_notional_per_side - position.notional)
                    notional = normalize_notional(notional, price, config)
                    if notional:
                        position.add(price, notional)
                        adds += 1
                        fees += notional * config.trading_fee_rate
        open_profit = 0.0
        gross_notional = 0.0
        for symbol, sides in positions.items():
            price = closes[symbol][index]
            for position in sides.values():
                if position:
                    open_profit += position.unrealized_profit(price)
                    gross_notional += position.notional
        worst_open = min(worst_open, open_profit)
        if index and index % config.funding_interval_bars == 0:
            for symbol, sides in positions.items():
                price = closes[symbol][index]
                long_notional = sides["long"].notional * 1 if sides["long"] else 0.0
                short_notional = sides["short"].notional * 1 if sides["short"] else 0.0
                funding += (long_notional - short_notional) * config.funding_rate_per_8h
        if config.margin_mode == "cross" and config.initial_cash + realized + open_profit <= gross_notional * config.maintenance_margin_rate:
            liquidations += 1
            break
        equity.append(config.initial_cash + realized + open_profit - fees - funding)
    result = {
        "initial_cash": config.initial_cash,
        "realized_profit": round(realized, 8),
        "open_profit": round(open_profit, 8),
        "fees": round(fees, 8),
        "funding": round(funding, 8),
        "net_profit": round(realized + open_profit - fees - funding, 8),
        "equity_end": round(equity[-1], 8) if equity else config.initial_cash,
        "equity_low": round(min(equity), 8) if equity else config.initial_cash,
        "worst_open_profit": round(worst_open, 8),
        "entries": entries,
        "adds": adds,
        "exits": exits,
        "burns": burns,
        "liquidations": liquidations,
        "orders": entries + adds + exits,
    }
    Path("artifacts/nextrade-portfolio-backtest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

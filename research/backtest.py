"""Small CSV backtest entry point for the NexTrade prototype."""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path

from core import Config, Leg, Position, TIMEFRAME_PRESETS, add_notional, add_trigger, burn_amount, burn_position, entry_signal, first_order_notional, macd_signal, take_profit_trigger
from margin import CrossMarginAccount, CrossMarginRules


def load_closes(path: Path) -> list[float]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = csv.DictReader(handle)
        required = {"close"}
        missing = required - set(rows.fieldnames or [])
        if missing:
            raise ValueError(f"CSV missing columns: {sorted(missing)}")
        return [float(row["close"]) for row in rows]


def load_config(path: Path) -> Config:
    data = json.loads(path.read_text(encoding="utf-8"))
    entry = data.pop("entry", {})
    exit_config = data.pop("exit", {})
    data.pop("trailing_stop", None)
    data.pop("risk", None)
    burn = data.pop("burn", {})
    ai = data.pop("ai", {})
    data.update(entry)
    if data.get("timeframe_preset") in TIMEFRAME_PRESETS:
        main_minutes, filter_minutes = TIMEFRAME_PRESETS[data["timeframe_preset"]]
        data["trend_timeframe_minutes"] = main_minutes
        data["filter_timeframe_minutes"] = filter_minutes
    data["guidance_mode"] = "whole" if exit_config.get("whole_guidance", False) else "pseudo"
    data["reverse_take_profit"] = exit_config.get("reverse_take_profit", False)
    data["reverse_tp_entry_timeframe_minutes"] = exit_config.get("reverse_tp_entry_timeframe_minutes", 240)
    data["reverse_tp_exit_timeframe_minutes"] = exit_config.get("reverse_tp_exit_timeframe_minutes", 60)
    data["trailing_enabled"] = exit_config.get("trailing_enabled", False)
    data["trailing_activation_pct"] = exit_config.get("trailing_activation_pct", 1.5)
    data["trailing_callback_pct"] = exit_config.get("trailing_callback_pct", 30.0)
    data["stop_loss_enabled"] = exit_config.get("stop_loss_enabled", False)
    data["stop_loss_pct"] = exit_config.get("stop_loss_pct", 30.0)
    data["exit_priority"] = tuple(item for item in exit_config.get("priority", ["stop_loss", "trailing_stop", "take_profit"]) if item != "burn")
    data["burn_enabled"] = burn.get("enabled", True)
    data["burn_profit_ratio"] = burn.get("profit_ratio", 0.5)
    data["burn_mode"] = burn.get("mode", "profit_ratio")
    data["burn_target_remaining_ratio"] = burn.get("target_remaining_ratio", 0.3)
    data["burn_scope"] = burn.get("scope", "symbol")
    data["burn_min_profit"] = burn.get("min_profit", 0.0)
    data["burn_priority"] = burn.get("priority", "after_take_profit")
    data["ai_enabled"] = ai.get("enabled", False)
    data["ai_lookback_bars"] = ai.get("lookback_bars", 96)
    data["ai_minimum_wait_bars"] = ai.get("minimum_wait_bars", 4)
    data["ai_stop_loss_enabled"] = ai.get("stop_loss_enabled", False)
    data["ai_stop_loss_amount"] = ai.get("stop_loss_amount", 0.0)
    anti_cascade = data.pop("anti_cascade", {})
    data["anti_cascade_enabled"] = anti_cascade.get("enabled", True)
    data["anti_cascade_bar_move_pct"] = anti_cascade.get("bar_move_pct", 2.0)
    return Config(**{key: value for key, value in data.items() if key in Config.__dataclass_fields__})


def aggregate_closes(closes: list[float], factor: int) -> list[float]:
    if factor <= 1:
        return closes
    return [closes[index] for index in range(factor - 1, len(closes), factor)]


def normalize_notional(notional: float, price: float, config: Config) -> float:
    if notional < config.min_order_notional:
        return 0.0
    if config.quantity_step <= 0:
        return notional
    quantity = math.floor((notional / price) / config.quantity_step) * config.quantity_step
    normalized = quantity * price
    return normalized if normalized >= config.min_order_notional else 0.0


def run(closes: list[float], config: Config) -> dict[str, float | int]:
    positions: dict[str, Position | None] = {"long": None, "short": None}
    realized = 0.0
    entries = 0
    exits = 0
    adds = 0
    burns = 0
    winning_exits = 0
    losing_exits = 0
    gross_wins = 0.0
    gross_losses = 0.0
    cycle_pnl = {"long": 0.0, "short": 0.0}
    completed_trades = 0
    winning_trades = 0
    losing_trades = 0
    trade_wins = 0.0
    trade_losses = 0.0
    fees = 0.0
    funding = 0.0
    liquidations = 0
    liquidation_price = None
    account = CrossMarginAccount(
        config.initial_cash,
        CrossMarginRules(config.maintenance_margin_rate, config.maintenance_deduction, config.fee_reserve_rate),
    )
    worst_open_profit = 0.0
    equity_curve = []
    for index, price in enumerate(closes):
        signal_index = index - 1 if config.signal_execution == "next_bar_open" else index
        main_closes = closes[: signal_index + 1]
        factor = max(1, config.filter_timeframe_minutes // config.trend_timeframe_minutes)
        filter_closes = aggregate_closes(main_closes, factor) if factor > 1 else main_closes
        signal = entry_signal(main_closes, config, filter_closes) if signal_index >= 0 else 0
        reverse_exit_closes = aggregate_closes(main_closes, max(1, config.reverse_tp_exit_timeframe_minutes // config.trend_timeframe_minutes))
        reverse_signal = macd_signal(reverse_exit_closes, config) if config.reverse_take_profit else 0
        for side, direction in (("long", 1), ("short", -1)):
            position = positions[side]
            if position is None and signal == direction:
                notional = first_order_notional(side, config)
                notional = normalize_notional(notional, price, config)
                if notional <= 0:
                    continue
                position = Position(side)
                position.legs.append(Leg(side, price, notional / price, "first"))
                positions[side] = position
                cycle_pnl[side] = 0.0
                entries += 1
                fees += notional * config.trading_fee_rate
                continue
            if position is None:
                continue
            if not position.legs:
                positions[side] = None
                continue
            position.update_exit_state(price, config)
            exit_conditions = {
                "stop_loss": position.stop_loss_trigger(price, config),
                "trailing_stop": position.trailing_trigger(price, config),
                "take_profit": take_profit_trigger(position, price, config),
            }
            if config.reverse_take_profit and position.add_count == 0 and position.unrealized_profit(price) >= 0:
                exit_conditions["take_profit"] = exit_conditions["take_profit"] or (
                    (side == "long" and reverse_signal < 0) or (side == "short" and reverse_signal > 0)
                )
            exit_reason = next((name for name in config.exit_priority if exit_conditions[name]), None)
            if exit_reason:
                profit = position.unrealized_profit(price)
                close_notional = position.notional
                if exit_reason == "take_profit" and config.take_profit_mode == "aggregate" and config.aggregate_close_mode == "partial":
                    before_notional = position.notional
                    partial_pnl = position.aggregate_close(price, config.aggregate_first_order_ratio)
                    realized += partial_pnl
                    cycle_pnl[side] += partial_pnl
                    fees += (before_notional - position.notional) * config.trading_fee_rate
                    close_notional = 0.0
                    if not position.legs:
                        positions[side] = None
                if close_notional and close_notional < position.notional:
                    realized += burn_position(position, price, close_notional)
                    fees += close_notional * config.trading_fee_rate
                else:
                    if close_notional:
                        realized += profit
                        cycle_pnl[side] += profit
                        fees += close_notional * config.trading_fee_rate
                        positions[side] = None
                if profit > 0:
                    winning_exits += 1
                    gross_wins += profit
                elif profit < 0:
                    losing_exits += 1
                    gross_losses += abs(profit)
                exits += 1
                burn_budget = burn_amount(profit, config)
                opposite = "short" if side == "long" else "long"
                if burn_budget and positions[opposite] is not None:
                    burn_budget = burn_amount(profit, config, positions[opposite].notional)
                    burn_pnl = burn_position(positions[opposite], price, burn_budget)
                    realized += burn_pnl
                    cycle_pnl[opposite] += burn_pnl
                    fees += burn_budget * config.trading_fee_rate
                    burns += 1
                    if not positions[opposite].legs:
                        positions[opposite] = None
                        completed_trades += 1
                        trade_result = cycle_pnl[opposite]
                        if trade_result > 0:
                            winning_trades += 1
                            trade_wins += trade_result
                        elif trade_result < 0:
                            losing_trades += 1
                            trade_losses += abs(trade_result)
                        cycle_pnl[opposite] = 0.0
                if positions[side] is None:
                    completed_trades += 1
                    trade_result = cycle_pnl[side]
                    if trade_result > 0:
                        winning_trades += 1
                        trade_wins += trade_result
                    elif trade_result < 0:
                        losing_trades += 1
                        trade_losses += abs(trade_result)
                    cycle_pnl[side] = 0.0
            elif add_trigger(position, price, config):
                if config.anti_cascade_enabled and index > 0:
                    bar_move_pct = abs(price / closes[index - 1] - 1) * 100
                    if bar_move_pct >= config.anti_cascade_bar_move_pct:
                        continue
                notional = min(add_notional(position, config), config.max_notional_per_side - position.notional)
                notional = normalize_notional(notional, price, config)
                if notional > 0:
                    position.add(price, notional)
                    adds += 1
                    fees += notional * config.trading_fee_rate
        current_open_profit = sum(position.unrealized_profit(price) for position in positions.values() if position)
        worst_open_profit = min(worst_open_profit, current_open_profit)
        account.long = positions["long"]
        account.short = positions["short"]
        if index > 0 and index % config.funding_interval_bars == 0:
            long_notional = account.long.notional if account.long else 0.0
            short_notional = account.short.notional if account.short else 0.0
            funding += (long_notional - short_notional) * config.funding_rate_per_8h
        if config.margin_mode == "cross" and (account.long or account.short) and account.liquidation_condition(price):
            for side in ("long", "short"):
                position = positions[side]
                if position:
                    liquidation_pnl = position.unrealized_profit(price)
                    realized += liquidation_pnl
                    cycle_pnl[side] += liquidation_pnl
                    positions[side] = None
                    completed_trades += 1
                    if cycle_pnl[side] > 0:
                        winning_trades += 1
                        trade_wins += cycle_pnl[side]
                    elif cycle_pnl[side] < 0:
                        losing_trades += 1
                        trade_losses += abs(cycle_pnl[side])
                    cycle_pnl[side] = 0.0
            liquidations += 1
            liquidation_price = price
            equity_curve.append(realized)
            break
        equity_curve.append(config.initial_cash + realized + current_open_profit)
    open_profit = sum(position.unrealized_profit(closes[-1]) for position in positions.values() if position)
    long_open_profit = positions["long"].unrealized_profit(closes[-1]) if positions["long"] else 0.0
    short_open_profit = positions["short"].unrealized_profit(closes[-1]) if positions["short"] else 0.0
    return {
        "realized_profit": round(realized, 8),
        "open_profit": round(open_profit, 8),
        "long_open_profit": round(long_open_profit, 8),
        "short_open_profit": round(short_open_profit, 8),
        "worst_open_profit": round(worst_open_profit, 8),
        "fees": round(fees, 8),
        "funding": round(funding, 8),
        "net_profit_before_fees": round(realized + open_profit - fees - funding, 8),
        "entries": entries,
        "adds": adds,
        "exits": exits,
        "orders": entries + adds + exits,
        "burns": burns,
        "winning_exits": winning_exits,
        "losing_exits": losing_exits,
        "win_rate_pct": round(winning_exits / exits * 100, 4) if exits else 0.0,
        "gross_wins": round(gross_wins, 8),
        "gross_losses": round(gross_losses, 8),
        "profit_factor": round(gross_wins / gross_losses, 8) if gross_losses else None,
        "completed_trades": completed_trades,
        "winning_trades": winning_trades,
        "losing_trades": losing_trades,
        "trade_win_rate_pct": round(winning_trades / completed_trades * 100, 4) if completed_trades else 0.0,
        "average_winning_trade": round(trade_wins / winning_trades, 8) if winning_trades else 0.0,
        "average_losing_trade": round(trade_losses / losing_trades, 8) if losing_trades else 0.0,
        "trade_profit_factor": round(trade_wins / trade_losses, 8) if trade_losses else None,
        "liquidations": liquidations,
        "liquidation_price": liquidation_price,
        "equity_start": round(equity_curve[0], 8) if equity_curve else 0.0,
        "equity_end": round(equity_curve[-1] - fees - funding, 8) if equity_curve else 0.0,
        "equity_low": round(min(equity_curve) - fees - funding, 8) if equity_curve else 0.0,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("csv", type=Path)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(load_closes(args.csv), load_config(args.config)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

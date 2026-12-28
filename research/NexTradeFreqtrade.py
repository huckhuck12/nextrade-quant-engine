"""Freqtrade adapter for the NexTrade research configuration.

The research engine supports simultaneous long and short positions. Freqtrade
keeps one Trade per pair in its normal futures mode, so this adapter exposes
the same directional signal and risk parameters for dry-run validation while
leaving dual-sided accounting to the research engine.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pandas as pd
from pandas import DataFrame

from freqtrade.persistence import Trade
from freqtrade.strategy import (IStrategy, IntParameter, DecimalParameter,
                                merge_informative_pair)


class NexTradeFreqtrade(IStrategy):
    INTERFACE_VERSION = 3

    can_short = True
    timeframe = "1h"
    informative_timeframe = "4h"
    process_only_new_candles = True
    startup_candle_count = 200

    use_exit_signal = False
    exit_profit_only = False
    ignore_roi_if_entry_signal = False

    minimal_roi = {"0": 0.015}
    stoploss = -0.30

    position_adjustment_enable = True
    max_entry_position_adjustment = 6

    first_margin = DecimalParameter(10.0, 10.0, default=10.0, decimals=2,
                                    space="buy", optimize=False)
    add_spacing = DecimalParameter(0.01, 0.01, default=0.01, decimals=4,
                                   space="buy", optimize=False)
    leverage_value = IntParameter(20, 20, default=20, space="buy", optimize=False)
    take_profit_pct = DecimalParameter(0.015, 0.015, default=0.015, decimals=4,
                                       space="sell", optimize=False)

    martingale_sequence = (2.0, 4.0, 8.0, 16.0, 32.0, 64.0)

    order_types = {
        "entry": "market",
        "exit": "market",
        "stoploss": "market",
        "stoploss_on_exchange": False,
    }

    @property
    def protections(self) -> list[dict[str, Any]]:
        return [
            {"method": "CooldownPeriod", "stop_duration_candles": 1},
            {
                "method": "MaxDrawdown",
                "lookback_period_candles": 72,
                "trade_limit": 20,
                "stop_duration_candles": 12,
                "max_allowed_drawdown": 0.30,
            },
        ]

    def leverage(self, pair: str, current_time: datetime, current_rate: float,
                 proposed_leverage: float, max_leverage: float,
                 entry_tag: str | None, side: str, **kwargs: Any) -> float:
        return min(float(self.leverage_value.value), max_leverage)

    def informative_pairs(self):
        return [(pair, self.informative_timeframe) for pair in self.dp.current_whitelist()]

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        for period in (4, 10, 60):
            dataframe[f"ema_{period}"] = dataframe["close"].ewm(span=period, adjust=False).mean()

        informative = self.dp.get_pair_dataframe(
            pair=metadata["pair"], timeframe=self.informative_timeframe
        )
        for period in (10, 60):
            informative[f"ema_{period}"] = informative["close"].ewm(
                span=period, adjust=False
            ).mean()
        dataframe = merge_informative_pair(
            dataframe, informative, self.timeframe, self.informative_timeframe,
            ffill=True,
        )
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        long_condition = (
            (dataframe["ema_4"] > dataframe["ema_10"])
            & (dataframe["close"] > dataframe["ema_60"])
            & (dataframe["close_4h"] > dataframe["ema_60_4h"])
            & (dataframe["volume"] > 0)
        )
        short_condition = (
            (dataframe["ema_4"] < dataframe["ema_10"])
            & (dataframe["close"] < dataframe["ema_60"])
            & (dataframe["close_4h"] < dataframe["ema_60_4h"])
            & (dataframe["volume"] > 0)
        )
        dataframe.loc[long_condition, ["enter_long", "enter_tag"]] = (1, "ema_1h_4h_long")
        dataframe.loc[short_condition, ["enter_short", "enter_tag"]] = (1, "ema_1h_4h_short")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    def custom_stake_amount(self, pair: str, current_time: datetime,
                            current_rate: float, proposed_stake: float,
                            min_stake: float | None, max_stake: float,
                            leverage: float, entry_tag: str | None,
                            side: str, **kwargs: Any) -> float:
        stake = float(self.first_margin.value)
        if min_stake is not None:
            stake = max(stake, min_stake)
        return min(stake, max_stake)

    def adjust_trade_position(self, trade: Trade, current_time: datetime,
                              current_rate: float, current_profit: float,
                              min_stake: float | None, max_stake: float,
                              current_entry_rate: float, current_exit_rate: float,
                              current_entry_profit: float, current_exit_profit: float,
                              **kwargs: Any):
        entries = trade.nr_of_successful_entries
        if entries >= len(self.martingale_sequence) + 1:
            return None
        if current_profit > -float(self.add_spacing.value):
            return None
        multiplier = self.martingale_sequence[entries - 1]
        stake = float(self.first_margin.value) * multiplier
        if min_stake is not None and stake < min_stake:
            stake = min_stake
        if stake > max_stake:
            return None
        return stake, "nextrade_add"

    def custom_exit(self, pair: str, trade: Trade, current_time: datetime,
                    current_rate: float, current_profit: float, **kwargs: Any):
        if current_profit >= float(self.take_profit_pct.value):
            return "nextrade_aggregate_tp"
        return None

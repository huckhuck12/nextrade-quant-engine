"""Configurable NexTrade-style backtest components.

The implementation keeps uncertain platform parameters explicit in Config.
It is intended for research and paper trading until exchange behaviour is
calibrated against observed NexTrade orders.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal


Side = Literal["long", "short"]
TakeProfitMode = Literal["tail", "whole", "aggregate"]

TIMEFRAME_PRESETS = {
    "5m_30m": (5, 30),
    "15m_1h": (15, 60),
    "15m_4h": (15, 240),
    "30m_2h": (30, 120),
    "1h_4h": (60, 240),
}


@dataclass
class Leg:
    side: Side
    price: float
    amount: float
    role: Literal["first", "add"]

    @property
    def notional(self) -> float:
        return self.price * self.amount


@dataclass
class Position:
    side: Side
    legs: list[Leg] = field(default_factory=list)
    best_profit: float = 0.0
    trailing_armed: bool = False

    @property
    def amount(self) -> float:
        return sum(leg.amount for leg in self.legs)

    @property
    def notional(self) -> float:
        return sum(leg.notional for leg in self.legs)

    @property
    def average_price(self) -> float:
        if self.amount == 0:
            return 0.0
        return self.notional / self.amount

    @property
    def add_count(self) -> int:
        return sum(leg.role == "add" for leg in self.legs)

    def add(self, price: float, notional: float) -> None:
        if price <= 0 or notional <= 0:
            raise ValueError("price and notional must be positive")
        self.legs.append(Leg(self.side, price, notional / price, "add"))

    def first_order_notional(self) -> float:
        return next((leg.notional for leg in self.legs if leg.role == "first"), 0.0)

    def aggregate_close_notional(self, config: "Config") -> float:
        if not self.legs:
            return 0.0
        return min(self.notional, self.legs[-1].notional + self.first_order_notional() * config.aggregate_first_order_ratio)

    def aggregate_close(self, price: float, first_order_ratio: float) -> float:
        """Sell the current add layer and 10% of the current first layer."""
        if not self.legs:
            return 0.0
        realized = 0.0
        first_leg = self.legs[0]
        last_add = next((leg for leg in reversed(self.legs) if leg.role == "add"), None)
        if last_add is not None and last_add is not first_leg:
            realized += self._reduce_leg(price, last_add, last_add.notional)
        if first_leg in self.legs:
            realized += self._reduce_leg(price, first_leg, first_leg.notional * first_order_ratio)
        self.legs = [leg for leg in self.legs if leg.amount > 1e-12]
        return realized

    def _reduce_leg(self, price: float, leg: Leg, notional: float) -> float:
        reduction = min(leg.notional, max(0.0, notional))
        if reduction <= 0:
            return 0.0
        fraction = reduction / leg.notional
        if self.side == "long":
            realized = (price - leg.price) * leg.amount * fraction
        else:
            realized = (leg.price - price) * leg.amount * fraction
        leg.amount *= 1 - fraction
        return realized

    def unrealized_profit(self, price: float) -> float:
        if self.side == "long":
            return sum((price - leg.price) * leg.amount for leg in self.legs)
        return sum((leg.price - price) * leg.amount for leg in self.legs)

    def update_exit_state(self, price: float, config: Config) -> float:
        profit = self.unrealized_profit(price)
        self.best_profit = max(self.best_profit, profit)
        activation = self.notional * config.trailing_activation_pct / 100
        self.trailing_armed = self.trailing_armed or profit >= activation
        return profit

    def stop_loss_trigger(self, price: float, config: Config) -> bool:
        if not config.stop_loss_enabled or self.notional <= 0:
            return False
        return self.unrealized_profit(price) <= -self.notional * config.stop_loss_pct / 100

    def trailing_trigger(self, price: float, config: Config) -> bool:
        if not config.trailing_enabled or not self.trailing_armed:
            return False
        return self.unrealized_profit(price) <= self.best_profit * (1 - config.trailing_callback_pct / 100)


@dataclass(frozen=True)
class Config:
    timeframe_minutes: int = 15
    initial_cash: float = 1000.0
    margin_mode: str = "cross"
    maintenance_margin_rate: float = 0.005
    maintenance_deduction: float = 0.0
    fee_reserve_rate: float = 0.0
    trading_fee_rate: float = 0.00055
    funding_rate_per_8h: float = 0.0001
    funding_interval_bars: int = 32
    leverage: float = 20.0
    safety_multiplier: float = 10.0
    long_first_margin: float = 0.5
    short_first_margin: float = 0.5
    ema_fast: int = 10
    ema_signal: int = 4
    ema_slow: int = 60
    entry_mode: str = "trend"
    timeframe_preset: str = "15m_1h"
    signal_confirmation: str = "close"
    signal_execution: str = "next_bar_open"
    use_trend: bool = True
    use_td_reversal: bool = False
    use_macd: bool = False
    trend_timeframe_minutes: int = 15
    filter_timeframe_minutes: int = 60
    td_ema_period: int = 60
    td_amplitude_pct: float = 4.0
    td_consecutive_bars: int = 1
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    combine_mode: str = "any"
    add_spacing_pct: float = 0.01
    add_spacing_basis: str = "last_leg_price"
    add_multiplier_mode: Literal["fixed", "martingale", "fibonacci"] = "fixed"
    add_multiplier: float = 1.0
    martingale_sequence: tuple[float, ...] = (2, 4, 8, 16, 32, 64)
    fibonacci_sequence: tuple[float, ...] = (1, 2, 3, 5, 8, 13, 21, 34, 55)
    max_adds: int = 12
    max_online_legs: int = 7
    min_order_notional: float = 0.0
    quantity_step: float = 0.0
    anti_cascade_enabled: bool = True
    anti_cascade_bar_move_pct: float = 2.0
    max_notional_per_side: float = 500.0
    max_one_sided_notional: float = 500.0
    single_side_action: str = "stop_new_adds"
    take_profit_mode: TakeProfitMode = "aggregate"
    take_profit_pct: float = 1.5
    aggregate_first_order_ratio: float = 0.1
    aggregate_close_mode: str = "partial"
    guidance_mode: str = "pseudo"
    reverse_take_profit: bool = False
    reverse_tp_entry_timeframe_minutes: int = 240
    reverse_tp_exit_timeframe_minutes: int = 60
    trailing_enabled: bool = False
    trailing_activation_pct: float = 1.5
    trailing_callback_pct: float = 30.0
    stop_loss_enabled: bool = False
    stop_loss_pct: float = 30.0
    exit_priority: tuple[str, ...] = ("stop_loss", "trailing_stop", "take_profit")
    burn_enabled: bool = True
    burn_profit_ratio: float = 0.5
    burn_mode: str = "profit_ratio"
    burn_target_remaining_ratio: float = 0.3
    burn_scope: str = "symbol"
    burn_min_profit: float = 0.0
    burn_priority: str = "after_take_profit"
    ai_enabled: bool = False
    ai_lookback_bars: int = 96
    ai_minimum_wait_bars: int = 4
    ai_stop_loss_enabled: bool = False
    ai_stop_loss_amount: float = 0.0
    max_drawdown_pct: float = 30.0

    def __post_init__(self) -> None:
        if self.initial_cash <= 0:
            raise ValueError("initial_cash must be positive")
        if self.margin_mode not in {"cross", "isolated"}:
            raise ValueError("margin_mode must be cross or isolated")
        if self.maintenance_margin_rate < 0 or self.maintenance_deduction < 0 or self.fee_reserve_rate < 0:
            raise ValueError("margin parameters must not be negative")
        if self.trading_fee_rate < 0 or self.funding_rate_per_8h < 0 or self.funding_interval_bars <= 0:
            raise ValueError("cost parameters are invalid")
        if self.leverage <= 0 or self.safety_multiplier <= 0 or self.max_adds < 0:
            raise ValueError("leverage and max_adds must be positive")
        if self.max_online_legs <= 0 or self.min_order_notional < 0 or self.quantity_step < 0:
            raise ValueError("order rule parameters are invalid")
        if not self.martingale_sequence or not self.fibonacci_sequence:
            raise ValueError("补仓序列不能为空")
        if self.anti_cascade_bar_move_pct < 0:
            raise ValueError("anti_cascade_bar_move_pct must not be negative")
        if self.long_first_margin <= 0 or self.short_first_margin <= 0:
            raise ValueError("first-order margin must be positive")
        if not 0 < self.add_spacing_pct:
            raise ValueError("add_spacing_pct must be positive")
        if self.take_profit_pct <= 0:
            raise ValueError("take_profit_pct must be positive")
        if self.signal_execution not in {"same_bar_close", "next_bar_open"}:
            raise ValueError("signal_execution must be same_bar_close or next_bar_open")
        if self.timeframe_preset not in TIMEFRAME_PRESETS:
            raise ValueError("unsupported timeframe_preset")
        if not self.exit_priority or any(item not in {"stop_loss", "trailing_stop", "take_profit"} for item in self.exit_priority):
            raise ValueError("exit_priority contains an unsupported exit")
        if self.reverse_tp_entry_timeframe_minutes <= 0 or self.reverse_tp_exit_timeframe_minutes <= 0:
            raise ValueError("reverse take-profit timeframes must be positive")
        if self.add_spacing_basis not in {"last_leg_price", "first_order_price", "average_price"}:
            raise ValueError("unsupported add_spacing_basis")
        if self.burn_scope not in {"symbol", "global", "side"}:
            raise ValueError("unsupported burn_scope")
        if self.burn_mode not in {"profit_ratio", "reduce_to_ratio"}:
            raise ValueError("unsupported burn_mode")
        if not 0 <= self.burn_target_remaining_ratio <= 1:
            raise ValueError("burn_target_remaining_ratio must be between 0 and 1")
        if self.combine_mode not in {"any", "all"}:
            raise ValueError("combine_mode must be any or all")
        if not 0 <= self.aggregate_first_order_ratio <= 1:
            raise ValueError("aggregate_first_order_ratio must be between 0 and 1")
        if self.aggregate_close_mode not in {"partial", "full"}:
            raise ValueError("aggregate_close_mode must be partial or full")
        if not 0 <= self.burn_profit_ratio <= 1:
            raise ValueError("burn_profit_ratio must be between 0 and 1")


def ema(values: list[float], period: int) -> list[float]:
    if period <= 0:
        raise ValueError("period must be positive")
    if not values:
        return []
    alpha = 2 / (period + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def ema4_direction(values: list[float]) -> int:
    """Return 1 for K1<K2<K3, -1 for K1>K2>K3, otherwise 0."""
    if len(values) < 3:
        return 0
    k1, k2, k3 = values[-3:]
    if k1 < k2 < k3:
        return 1
    if k1 > k2 > k3:
        return -1
    return 0


class TrendSignalState:
    """Incremental EMA calculation with the same seed and recurrence as trend_signal."""

    def __init__(self, config: Config):
        self.periods = (config.ema_fast, config.ema_signal, config.ema_slow)
        self.alphas = tuple(2 / (period + 1) for period in self.periods)
        self.fast = self.slow = None
        self.signal_values = []
        self.count = self.slow_count = 0

    @staticmethod
    def next_ema(previous, value, alpha):
        return value if previous is None else alpha * value + (1-alpha) * previous

    def append(self, price, filter_close):
        self.count += 1
        self.fast = self.next_ema(self.fast, price, self.alphas[0])
        previous = self.signal_values[-1] if self.signal_values else None
        self.signal_values.append(self.next_ema(previous, price, self.alphas[1]))
        self.signal_values = self.signal_values[-3:]
        if filter_close:
            self.slow_count += 1
            self.slow = self.next_ema(self.slow, price, self.alphas[2])

    def direction(self):
        if self.count < max(self.periods[:2]) + 2 or self.slow_count < self.periods[2]:
            return 0
        direction = ema4_direction(self.signal_values)
        if self.fast > self.slow and direction > 0:
            return 1
        if self.fast < self.slow and direction < 0:
            return -1
        return 0


def trend_signal(closes: list[float], config: Config, filter_closes: list[float] | None = None) -> int:
    """EMA10/EMA60 filter with EMA4 direction.

    Signals are confirmed on the supplied closing bar. The caller decides
    whether the order is placed on this bar or the next bar.
    """
    if len(closes) < max(config.ema_fast, config.ema_signal) + 2:
        return 0
    fast = ema(closes, config.ema_fast)
    slow_source = filter_closes if filter_closes is not None else closes
    if len(slow_source) < config.ema_slow:
        return 0
    slow = ema(slow_source, config.ema_slow)
    signal = ema(closes, config.ema_signal)
    direction = ema4_direction(signal)
    if fast[-1] > slow[-1] and direction > 0:
        return 1
    if fast[-1] < slow[-1] and direction < 0:
        return -1
    return 0


def macd_signal(closes: list[float], config: Config) -> int:
    if len(closes) < config.macd_slow + config.macd_signal + 2:
        return 0
    fast = ema(closes, config.macd_fast)
    slow = ema(closes, config.macd_slow)
    line = [left - right for left, right in zip(fast, slow)]
    signal = ema(line, config.macd_signal)
    if line[-2] <= signal[-2] and line[-1] > signal[-1]:
        return 1
    if line[-2] >= signal[-2] and line[-1] < signal[-1]:
        return -1
    return 0


def td_reversal_signal(closes: list[float], config: Config) -> int:
    """Counter-trend signal from the documented EMA60 and consecutive move rule.

    The source material gives the direction and sample amplitude thresholds,
    but does not define candle-body versus high-low measurement. This version
    uses close-to-close movement and keeps the threshold configurable.
    """
    count = max(1, config.td_consecutive_bars)
    if len(closes) < config.td_ema_period + count + 1:
        return 0
    slow = ema(closes, config.td_ema_period)[-1]
    changes = [((closes[index] / closes[index - 1]) - 1) * 100 for index in range(len(closes) - count, len(closes))]
    threshold = config.td_amplitude_pct
    if closes[-1] < slow and all(change <= -threshold for change in changes):
        return 1
    if closes[-1] > slow and all(change >= threshold for change in changes):
        return -1
    return 0


def entry_signal(closes: list[float], config: Config, filter_closes: list[float] | None = None) -> int:
    signals = []
    if config.use_trend:
        signals.append(trend_signal(closes, config, filter_closes))
    if config.use_td_reversal:
        signals.append(td_reversal_signal(closes, config))
    if config.use_macd:
        signals.append(macd_signal(closes, config))
    active = [signal for signal in signals if signal]
    if not active:
        return 0
    if config.combine_mode == "all":
        if all(signal == 1 for signal in active):
            return 1
        if all(signal == -1 for signal in active):
            return -1
        return 0
    if active.count(1) > active.count(-1):
        return 1
    if active.count(-1) > active.count(1):
        return -1
    return 0


def add_notional(position: Position, config: Config) -> float:
    if config.add_multiplier_mode == "fixed":
        return position.first_order_notional() * config.add_multiplier
    if config.add_multiplier_mode == "martingale":
        index = min(position.add_count, len(config.martingale_sequence) - 1)
        return position.first_order_notional() * config.martingale_sequence[index]
    if config.add_multiplier_mode == "fibonacci":
        index = min(position.add_count, len(config.fibonacci_sequence) - 1)
        return position.first_order_notional() * config.fibonacci_sequence[index]
    raise ValueError(f"unsupported add_multiplier_mode: {config.add_multiplier_mode}")


def first_order_notional(side: Side, config: Config) -> float:
    margin = config.long_first_margin if side == "long" else config.short_first_margin
    return margin * config.leverage * config.safety_multiplier


def add_trigger(position: Position, price: float, config: Config) -> bool:
    if not position.legs or position.add_count >= config.max_adds or len(position.legs) >= config.max_online_legs:
        return False
    if position.notional >= config.max_notional_per_side:
        return False
    last_price = position.legs[-1].price
    if position.side == "long":
        return price <= last_price * (1 - config.add_spacing_pct / 100)
    return price >= last_price * (1 + config.add_spacing_pct / 100)


def take_profit_target(position: Position, config: Config) -> float:
    rate = config.take_profit_pct / 100
    if config.take_profit_mode == "whole":
        base = position.notional
    elif config.take_profit_mode == "tail":
        base = position.legs[-1].notional
    elif config.take_profit_mode == "aggregate":
        base = position.legs[-1].notional + position.first_order_notional() * config.aggregate_first_order_ratio
    else:
        raise ValueError(f"unsupported take_profit_mode: {config.take_profit_mode}")
    return base * rate


def take_profit_trigger(position: Position, price: float, config: Config) -> bool:
    return position.unrealized_profit(price) >= take_profit_target(position, config)


def burn_amount(realized_profit: float, config: Config, opposite_notional: float = 0.0) -> float:
    if not config.burn_enabled or realized_profit <= 0:
        return 0.0
    if config.burn_mode == "reduce_to_ratio" and opposite_notional > 0:
        return opposite_notional * (1 - config.burn_target_remaining_ratio)
    return max(0.0, realized_profit - config.burn_min_profit) * config.burn_profit_ratio


def burn_position(position: Position | None, price: float, amount: float) -> float:
    """Reduce the newest legs by notional and return the realized PnL."""
    if position is None or amount <= 0:
        return 0.0
    realized = 0.0
    remaining = amount
    for leg in reversed(position.legs):
        if remaining <= 0:
            break
        reduction = min(leg.notional, remaining)
        fraction = reduction / leg.notional
        if position.side == "long":
            realized += (price - leg.price) * leg.amount * fraction
        else:
            realized += (leg.price - price) * leg.amount * fraction
        leg.amount *= 1 - fraction
        remaining -= reduction
    position.legs = [leg for leg in position.legs if leg.amount > 1e-12]
    return realized

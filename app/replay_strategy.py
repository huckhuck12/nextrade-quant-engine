"""NexTrade order adapter for NautilusTrader's simulated venue."""
from collections import Counter, deque
from dataclasses import dataclass, field
import sys

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.trading.strategy import Strategy

from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research"))
from core import (Leg, Position, TrendSignalState, add_notional, add_trigger, burn_amount,
                  entry_signal, first_order_notional, take_profit_trigger)


@dataclass
class Pending:
    side: str
    kind: str
    reductions: deque = field(default_factory=deque)
    order_amount: float = 0.0
    added_leg: Leg | None = None
    realized: float = 0.0
    fees: float = 0.0


class NexTradeStrategy(Strategy):
    """Shared NexTrade strategy used by replay and execution adapters."""
    def __init__(self, instrument, bar_type, rules, start_ns, tag, margin_audit, exposure):
        super().__init__(StrategyConfig(oms_type="HEDGING", order_id_tag=tag))
        self.instrument = instrument
        self.bar_type = bar_type
        self.weekly_universe = None
        self.rotation_blocks = Counter()
        self.first_fill_times = []
        self.minute_bar_type = None
        self.rules = rules
        self.margin_audit = margin_audit
        self.exposure = exposure
        self.blocked_exposure = Counter()
        self.stop_fill_timestamps = {}
        self.start_ns = start_ns
        self.sides = {side: Position(side) for side in ("long", "short")}
        self.position_ids = {}
        self.serial = 0
        self.pending = {}
        self.burn_queue = {}
        self.closes = []
        self.filter_closes = []
        self.trend = TrendSignalState(rules)
        self.fills = Counter()
        self.orders_completed = Counter()
        self.rejections = Counter()
        self.below_minimum = Counter()
        self.overlap_bars = 0
        self.fees = 0.0
        self.layer_pnl = 0.0
        self.cycle_pnl = dict.fromkeys(self.sides, 0.0)
        self.closed_cycles = []

    def on_start(self):
        self.subscribe_bars(self.bar_type)
        if getattr(self, "protection_bar", None) is not None:
            self.subscribe_bars(self.protection_bar)
        if self.minute_bar_type is not None:
            self.subscribe_bars(self.minute_bar_type)

    def entry_direction(self):
        rules = self.rules
        if (rules.use_trend and not rules.use_td_reversal and not rules.use_macd
                and self.trend.periods == (rules.ema_fast, rules.ema_signal, rules.ema_slow)):
            return self.trend.direction()
        return entry_signal(self.closes, rules, self.filter_closes)

    def submit(self, side, kind, amount, price, reductions=(), force_close=False):
        # A final reduction can be a few floating-point units below the lot step.
        # Use the venue quantity only when the plan covers the entire side.
        if reductions and not force_close:
            remaining = self.sides[side].amount - amount
            force_close = abs(remaining) <= min(1e-10, float(self.instrument.size_increment) * 1e-6)
        if force_close:
            tracked = self.cache.position(self.position_ids[side])
            if tracked is None or tracked.is_closed or abs(float(tracked.quantity) - amount) > 1e-8:
                raise RuntimeError(f"Cannot safely close unmatched position {side}: {self.instrument.id}")
            quantity = tracked.quantity
        else:
            if amount < float(self.instrument.size_increment):
                self.below_minimum[kind] += 1
                return
            quantity = self.instrument.make_qty(amount, round_down=True)
        closing = bool(reductions)
        if float(quantity) < float(self.instrument.min_quantity) or (
            not closing and float(quantity) * price < float(self.instrument.min_notional.as_decimal())
        ):
            self.below_minimum[kind] += 1
            return
        if not closing and not self.exposure.allows(self, side, float(quantity)):
            self.blocked_exposure[kind] += 1
            return
        if kind == "entry":
            self.serial += 1
            self.position_ids[side] = PositionId(f"{self.instrument.id}-{side}-{self.serial}")
        order_side = OrderSide.BUY if (side == "long") != closing else OrderSide.SELL
        order = self.order_factory.market(self.instrument.id, order_side, quantity,
                                          reduce_only=closing, tags=[kind])
        self.pending[order.client_order_id] = Pending(side, kind, deque(reductions), order_amount=float(quantity))
        self.submit_order(order, position_id=self.position_ids[side])

    def on_bar(self, bar):
        price = float(bar.close)
        if self.minute_bar_type is not None and bar.bar_type == self.minute_bar_type:
            if self.margin_audit.portfolio_stop is not None or self.margin_audit.payout_pending is not None:
                occupied = {item.side for item in self.pending.values()}
                for side, position in self.sides.items():
                    if position.legs and side not in occupied:
                        reason = "portfolio_stop" if self.margin_audit.portfolio_stop is not None else "portfolio_payout"
                        self.stop_position(side, position, price, reason)
            return
        intraday = getattr(self, "protection_bar", None) is not None and bar.bar_type == self.protection_bar
        startup = intraday and getattr(self, "startup_entry", False)
        if intraday:
            self.exposure.prices[self.instrument.id] = price
            if bar.ts_event <= self.start_ns:
                return
            signal = self.entry_direction() if startup else None
            startup_symbols = getattr(self, "startup_symbols", None)
            selected = startup and (
                self.instrument.raw_symbol.value in startup_symbols
                if startup_symbols is not None
                else self.weekly_universe.selected(self.instrument.raw_symbol.value, bar.ts_event)
            )
        else:
            self.exposure.prices[self.instrument.id] = price
            previous = self.closes[-1] if self.closes else price
            self.closes.append(price)
            filter_close = bar.ts_event % (self.rules.filter_timeframe_minutes * 60 * 10**9) == 0
            if filter_close:
                self.filter_closes.append(price)
            self.trend.append(price, filter_close)
            if bar.ts_event <= self.start_ns:
                return
            if all(position.legs for position in self.sides.values()):
                self.overlap_bars += 1
            selected = self.weekly_universe is None or self.weekly_universe.selected(self.instrument.raw_symbol.value, bar.ts_event)
            signal = self.entry_direction()
        for side, direction in (("long", 1), ("short", -1)):
            if any(item.side == side for item in self.pending.values()):
                continue
            position = self.sides[side]
            if self.margin_audit.portfolio_stop is not None or self.margin_audit.payout_pending is not None:
                if position.legs:
                    reason = "portfolio_stop" if self.margin_audit.portfolio_stop is not None else "portfolio_payout"
                    self.stop_position(side, position, price, reason)
                continue
            if position.legs and position.stop_loss_trigger(price, self.rules):
                self.stop_position(side, position, price, "position_stop")
                continue
            burn_profit = self.burn_queue.pop(side, 0.0)
            if burn_profit > 0 and position.legs and position.unrealized_profit(price) < 0:
                budget = burn_amount(burn_profit, self.rules, position.notional)
                plan = []
                for leg in reversed(position.legs):
                    amount = min(leg.amount, budget / leg.price)
                    if amount > 0:
                        plan.append((leg, amount))
                        budget -= amount * leg.price
                if plan:
                    self.submit(side, "burn", sum(n for _, n in plan), price, plan)
                    continue
            if not position.legs:
                if direction == signal:
                    if not selected:
                        self.rotation_blocks["deselected_entry"] += 1
                        continue
                    if self.weekly_universe is not None and not self.weekly_universe.has_slot(self):
                        self.rotation_blocks["no_slot"] += 1
                        continue
                    notional = min(first_order_notional(side, self.rules), self.rules.max_notional_per_side)
                    self.submit(side, "entry", notional / price, price)
                continue
            if take_profit_trigger(position, price, self.rules):
                first, tail = position.legs[0], position.legs[-1]
                plan = [(tail, tail.amount)]
                if first is not tail:
                    plan.append((first, first.amount * self.rules.aggregate_first_order_ratio))
                self.submit(side, "aggregate_tp", sum(n for _, n in plan), price, plan)
                continue
            if intraday:
                continue
            if self.rules.anti_cascade_enabled and abs(price / previous - 1) * 100 >= self.rules.anti_cascade_bar_move_pct:
                continue
            if add_trigger(position, price, self.rules):
                if not selected:
                    self.rotation_blocks["deselected_add"] += 1
                    continue
                notional = min(add_notional(position, self.rules), self.rules.max_notional_per_side - position.notional)
                self.submit(side, "add", notional / price, price)

    def stop_position(self, side, position, price, reason):
        self.burn_queue.pop(side, None)
        plan = [(leg, leg.amount) for leg in reversed(position.legs)]
        self.submit(side, reason, position.amount, price, plan, force_close=True)

    def on_order_filled(self, event):
        item = self.pending[event.client_order_id]
        position = self.sides[item.side]
        size = float(event.last_qty)
        price = float(event.last_px)
        fee = float(event.commission.as_decimal())
        self.fills[item.kind] += 1
        if hasattr(self, "paper_fills"):
            self.paper_fills.append((self.instrument.raw_symbol.value, item.side, item.kind, price, size))
        if item.kind in {"portfolio_stop", "position_stop"}:
            self.stop_fill_timestamps[item.kind] = event.ts_event
        self.fees += fee
        item.fees += fee
        self.cycle_pnl[item.side] -= fee
        if item.kind in ("entry", "add"):
            if item.added_leg is None:
                if item.kind == "entry":
                    self.first_fill_times.append(event.ts_event)
                item.added_leg = Leg(item.side, price, size, "first" if item.kind == "entry" else "add")
                position.legs.append(item.added_leg)
            else:
                leg = item.added_leg
                leg.price = (leg.notional + size * price) / (leg.amount + size)
                leg.amount += size
        else:
            pnl = 0.0
            while size > 1e-10 and item.reductions:
                leg, planned = item.reductions.popleft()
                matched = min(planned, size)
                direction = 1 if item.side == "long" else -1
                pnl += direction * (price - leg.price) * matched
                leg.amount -= matched
                size -= matched
                if planned - matched > 1e-10:
                    item.reductions.appendleft((leg, planned - matched))
            if size > 1e-10:
                raise RuntimeError("Reduction fill exceeded its allocation")
            position.legs[:] = [leg for leg in position.legs if leg.amount > 1e-10]
            self.layer_pnl += pnl
            item.realized += pnl
            self.cycle_pnl[item.side] += pnl
            if not position.legs:
                self.closed_cycles.append(self.cycle_pnl[item.side])
                self.cycle_pnl[item.side] = 0.0
        if self.cache.order(event.client_order_id).is_closed:
            self.orders_completed[item.kind] += 1
            self.finish(event.client_order_id)

    def finish(self, order_id):
        item = self.pending.pop(order_id, None)
        if item and item.kind == "aggregate_tp" and item.realized > item.fees:
            opposite = "short" if item.side == "long" else "long"
            self.burn_queue[opposite] = self.burn_queue.get(opposite, 0.0) + item.realized - item.fees

    def on_order_rejected(self, event):
        item = self.pending.get(event.client_order_id)
        if item:
            self.rejections[f"{item.kind}: {event.reason}"] += 1
        self.finish(event.client_order_id)

    on_order_denied = on_order_rejected

    def on_order_canceled(self, event):
        self.finish(event.client_order_id)

    on_order_expired = on_order_canceled

    def verify_positions(self):
        assert not self.pending, f"Unresolved orders: {self.pending}"
        for side, position in self.sides.items():
            actual = self.cache.position(self.position_ids[side]) if side in self.position_ids else None
            size = float(actual.quantity) if actual is not None else 0.0
            assert abs(size - position.amount) < 1e-8, (side, size, position.amount)


NexTradeReplayStrategy = NexTradeStrategy

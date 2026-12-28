"""Cross-margin and liquidation calculations from the NexTrade glossary."""

from __future__ import annotations

from dataclasses import dataclass

from core import Position


@dataclass(frozen=True)
class CrossMarginRules:
    maintenance_margin_rate: float = 0.005
    maintenance_deduction: float = 0.0
    fee_reserve_rate: float = 0.0


@dataclass
class CrossMarginAccount:
    wallet_balance: float
    rules: CrossMarginRules
    long: Position | None = None
    short: Position | None = None

    def unrealized_profit(self, price: float) -> float:
        total = 0.0
        if self.long:
            total += self.long.unrealized_profit(price)
        if self.short:
            total += self.short.unrealized_profit(price)
        return total

    def gross_notional(self, price: float) -> float:
        total = 0.0
        if self.long:
            total += self.long.amount * price
        if self.short:
            total += self.short.amount * price
        return total

    def maintenance_margin(self, price: float) -> float:
        margin = self.gross_notional(price) * self.rules.maintenance_margin_rate
        margin -= self.rules.maintenance_deduction
        margin += self.gross_notional(price) * self.rules.fee_reserve_rate
        return max(0.0, margin)

    def margin_balance(self, price: float) -> float:
        return self.wallet_balance + self.unrealized_profit(price)

    def margin_ratio(self, price: float) -> float:
        balance = self.margin_balance(price)
        if balance <= 0:
            return float("inf")
        return self.maintenance_margin(price) / balance

    def liquidation_condition(self, price: float) -> bool:
        return self.margin_balance(price) <= self.maintenance_margin(price)

    def liquidation_price(self, current_price: float, direction: str) -> float | None:
        """Find an account-level liquidation price by bisection.

        ``direction`` is ``lower`` for a falling-price liquidation and ``upper``
        for a rising-price liquidation. A hedge with enough offset may have no
        liquidation bound in one direction, which returns None.
        """
        if current_price <= 0 or direction not in {"lower", "upper"}:
            raise ValueError("current_price must be positive and direction must be lower or upper")
        if self.liquidation_condition(current_price):
            return current_price
        bound = current_price
        if direction == "lower":
            for _ in range(100):
                bound *= 0.9
                if self.liquidation_condition(bound):
                    low, high = bound, current_price
                    break
            else:
                return None
        else:
            for _ in range(100):
                bound *= 1.1
                if self.liquidation_condition(bound):
                    low, high = current_price, bound
                    break
            else:
                return None
        for _ in range(80):
            middle = (low + high) / 2
            if self.liquidation_condition(middle) == (direction == "lower"):
                low = middle
            else:
                high = middle
        return (low + high) / 2


def first_order_notional_from_principal(
    principal: float,
    leverage: float,
    safety_multiplier: float = 10.0,
) -> float:
    if principal <= 0 or leverage <= 0 or safety_multiplier <= 0:
        raise ValueError("principal, leverage and safety_multiplier must be positive")
    return principal * leverage * safety_multiplier

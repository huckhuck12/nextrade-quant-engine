"""Shared order admission limits for the Binance hedge replay."""
from math import isfinite


class PortfolioExposure:
    def __init__(self, gross_limit, net_limit):
        self.gross_limit = self.validate(gross_limit)
        self.net_limit = self.validate(net_limit)
        self.strategies = {}
        self.prices = {}

    @staticmethod
    def validate(value):
        if value is None:
            return None
        value = float(value)
        if not isfinite(value) or value <= 0:
            raise ValueError("Exposure limits must be finite and positive")
        return value

    def allows(self, strategy, side, quantity):
        if self.gross_limit is None and self.net_limit is None:
            return True
        gross = net = 0.0
        target_net = 0.0
        for other in self.strategies.values():
            quantities = {name: pos.amount for name, pos in other.sides.items()}
            for pending in other.pending.values():
                if pending.kind in {"entry", "add"}:
                    filled = pending.added_leg.amount if pending.added_leg is not None else 0.0
                    quantities[pending.side] += max(0.0, pending.order_amount - filled)
            price = self.prices.get(other.instrument.id)
            if price is None:
                if any(quantities.values()):
                    raise RuntimeError("Open exposure without a price")
                continue
            gross += (quantities["long"] + quantities["short"]) * price
            signed = (quantities["long"] - quantities["short"]) * price
            net += abs(signed)
            if other is strategy:
                target_net = signed
        extra = quantity * self.prices[strategy.instrument.id]
        proposed_net = net - abs(target_net) + abs(target_net + (extra if side == "long" else -extra))
        gross_ok = self.gross_limit is None or gross + extra <= self.gross_limit + 1e-8
        net_ok = self.net_limit is None or proposed_net <= max(net, self.net_limit) + 1e-8
        return gross_ok and net_ok

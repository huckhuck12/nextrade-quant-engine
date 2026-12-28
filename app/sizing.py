from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from math import isfinite

from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.objects import Money


class Sizing:
    def __init__(self, rules, config, exposure=None):
        self.base = rules
        self.first = self.ratio(config, "first_margin")
        self.limit = self.ratio(config, "side_cap")
        self.gross = self.ratio(config, "gross_exposure")
        self.net = self.ratio(config, "net_exposure")
        self.exposure = exposure
        if exposure is None and (self.gross is not None or self.net is not None):
            raise ValueError("Proportional portfolio limits require portfolio exposure tracking")
        self.withdraw = float(config.get("monthly_withdraw_pct", 0)) / 100
        if not 0 <= self.withdraw <= 1:
            raise ValueError("monthly_withdraw_pct must be between 0 and 100")
        self.watermark = float(rules.initial_cash)
        self.payouts = []
        self.last_month = None

    @staticmethod
    def ratio(config, name):
        mode = config.get(name + "_mode", "fixed")
        if mode == "fixed":
            return None
        if mode != "equity_pct":
            raise ValueError(f"Invalid {name} mode")
        value = float(config[name + "_pct"]) / 100
        if not isfinite(value) or value <= 0 or (name == "first_margin" and value > 1):
            raise ValueError(f"Invalid {name} percentage")
        return value

    def update(self, strategies, equity):
        if equity <= 0:
            return
        if self.gross is not None:
            self.exposure.gross_limit = equity * self.gross
        if self.net is not None:
            self.exposure.net_limit = equity * self.net
        if self.first is None and self.limit is None:
            return
        changes = {}
        if self.first is not None:
            changes.update(long_first_margin=equity*self.first, short_first_margin=equity*self.first)
        if self.limit is not None:
            changes["max_notional_per_side"] = equity*self.limit
        rules = replace(self.base, **changes)
        for strategy in strategies.values():
            strategy.rules = rules

    def settle(self, ledger, cash, positions):
        audit = ledger.margin_audit
        if not self.withdraw or ledger.timestamp <= audit.start_ns or audit.portfolio_stop:
            return
        dt = datetime.fromtimestamp(ledger.timestamp / 1e9, timezone.utc)
        if (dt.day, dt.hour, dt.minute) != (1, 0, 0) or self.last_month == (dt.year, dt.month):
            return
        self.last_month = (dt.year, dt.month)
        excess = audit.end_equity - self.watermark
        if excess <= 0:
            return
        used = sum(float(p.quantity) * float(audit.marks[ledger.by_symbol[p.instrument_id]][ledger.timestamp][0]) for p in positions) / float(audit.leverage)
        available = min(float(cash), audit.end_equity) - used
        amount = round(min(excess*self.withdraw, available), 8)
        if amount <= 0:
            return
        ledger.exchange.adjust_account(Money(-Decimal(str(amount)), USDT))
        self.watermark = audit.end_equity - amount
        audit.peak_equity -= amount
        audit.end_equity -= amount
        ledger.peak -= amount
        ledger.equity -= amount
        self.payouts.append(dict(at=dt.isoformat(), amount=amount, equity=ledger.equity))

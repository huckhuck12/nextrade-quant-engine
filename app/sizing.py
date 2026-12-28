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
        self.withdrawal_steps = [(float(step["equity"]), float(step["amount"]))
                                 for step in config.get("equity_withdrawal_steps", [])]
        thresholds = [equity for equity, _ in self.withdrawal_steps]
        if thresholds != sorted(set(thresholds)) or any(
            not isfinite(equity) or not isfinite(amount) or not 0 < amount <= equity - float(rules.initial_cash)
            for equity, amount in self.withdrawal_steps
        ):
            raise ValueError("Equity withdrawal steps must increase and preserve initial trading capital")
        if self.withdraw and self.withdrawal_steps:
            raise ValueError("Choose monthly or equity milestone withdrawals")
        self.next_step = 0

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
        if self.withdrawal_steps:
            self.settle_milestone(ledger, cash, positions)
            return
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
        self.withdraw_cash(ledger, amount, dt, "monthly")
        self.watermark = audit.end_equity

    def settle_milestone(self, ledger, cash, positions):
        audit = ledger.margin_audit
        if audit.first_maintenance_breach is not None:
            audit.payout_pending = None
            return
        if audit.payout_pending is None and audit.portfolio_stop is None and self.next_step < len(self.withdrawal_steps):
            threshold, requested = self.withdrawal_steps[self.next_step]
            if audit.end_equity >= threshold:
                audit.payout_pending = dict(equity=threshold, amount=requested, timestamp=ledger.timestamp)
        if audit.payout_pending is None or positions or any(strategy.pending for strategy in ledger.strategies.values()):
            return
        step = audit.payout_pending
        # Settle against actual cash after the closing fills, including fees.
        amount = round(max(0, min(step["amount"], float(cash))), 8)
        dt = datetime.fromtimestamp(ledger.timestamp / 1e9, timezone.utc)
        if amount > 0:
            self.withdraw_cash(ledger, amount, dt, "milestone", step["equity"])
        if audit.end_equity <= 0 and audit.portfolio_stop is None:
            audit.portfolio_stop = dict(timestamp=dt.isoformat(), equity=0, reason="funds_withdrawn")
        self.next_step += 1
        audit.payout_pending = None

    def withdraw_cash(self, ledger, amount, dt, reason, threshold=None):
        audit = ledger.margin_audit
        ledger.exchange.adjust_account(Money(-Decimal(str(amount)), USDT))
        audit.peak_equity -= amount
        audit.end_equity -= amount
        audit.withdrawn += amount
        ledger.peak -= amount
        ledger.equity -= amount
        self.payouts.append(dict(at=dt.isoformat(), amount=amount, equity=ledger.equity, reason=reason, threshold=threshold))

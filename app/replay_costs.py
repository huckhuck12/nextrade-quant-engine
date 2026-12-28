"""Binance USD-M historical funding and hourly equity for offline replay."""
from collections import Counter, deque
from decimal import Decimal
from functools import lru_cache
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from nautilus_trader.backtest.modules import SimulationModule
from nautilus_trader.config import SimulationModuleConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import Bar
from nautilus_trader.model.enums import BarAggregation
from nautilus_trader.model.objects import Money


def account_fees(symbols, fallback_symbol=None):
    report = json.loads(Path("/app/data/binance-account-fees.json").read_text())
    if report["testnet"] or report["source"] != "Binance USD-M commissionRate":
        raise ValueError("A production Binance USD-M fee snapshot is required.")
    rates=report["rates"]
    proxies=[symbol for symbol in symbols if symbol not in rates]
    if proxies and fallback_symbol is None:
        raise ValueError("Missing account fee rates for a replay symbol")
    return {symbol: rates[symbol] if symbol in rates else rates[fallback_symbol] for symbol in symbols}, report["checked_at"], proxies


@lru_cache(maxsize=48)
def funding_history(symbol, start_ms, end_ms):
    cursor = start_ms
    events = []
    while cursor < end_ms:
        query = urlencode(dict(symbol=symbol, startTime=cursor, endTime=end_ms - 1, limit=1000))
        with urlopen(f"https://fapi.binance.com/fapi/v1/fundingRate?{query}", timeout=30) as response:
            page = json.load(response)
        if not isinstance(page, list):
            raise ValueError(f"Unexpected funding response for {symbol}")
        for row in page:
            timestamp = int(row["fundingTime"])
            rate, mark = Decimal(row["fundingRate"]), Decimal(row["markPrice"])
            if row["symbol"] != symbol or not cursor <= timestamp < end_ms or not rate.is_finite() or not mark.is_finite() or mark <= 0:
                raise ValueError(f"Invalid funding data for {symbol}")
            events.append((timestamp * 1_000_000, symbol, rate, mark))
            cursor = timestamp + 1
        if len(page) < 1000:
            break
    if not events:
        raise ValueError(f"No funding data for {symbol}")
    return events


class ReplayAccount(SimulationModule):
    def __init__(self, initial_cash, margin_audit):
        super().__init__(SimulationModuleConfig())
        self.events = deque()
        self.margin_audit = margin_audit
        self.sizing = None
        self.minute_risk = None
        self.strategies = {}
        self.marks = {}
        self.processed = Counter()
        self.funding = Counter()
        self.received = Counter()
        self.paid = Counter()
        self.timestamp = None
        self.peak = self.minimum = self.equity = float(initial_cash)
        self.max_drawdown = self.max_drawdown_u = 0.0

    def pre_process(self, data):
        if not isinstance(data, Bar):
            return
        ts = data.ts_event
        if self.timestamp is not None and ts > self.timestamp:
            self.sample_equity()
            self.timestamp = None
        if self.minute_risk is not None:
            self.minute_risk.before_timestamp(ts, self.exchange, self.margin_audit, self.strategies)
            if data.bar_type.spec.step == 1 and data.bar_type.spec.aggregation == BarAggregation.MINUTE:
                return
        self.timestamp = ts
        while self.events and self.events[0][0] <= ts:
            _, symbol, rate, mark = self.events.popleft()
            strategy = self.strategies[symbol]
            self.processed[symbol] += 1
            for side, position in strategy.sides.items():
                size = self.exchange.cache.position(strategy.position_ids[side]) if side in strategy.position_ids else None
                if size is None or size.is_closed:
                    continue
                direction = -1 if side == "long" else 1
                adjustment = Money(direction * size.quantity.as_decimal() * mark * rate, USDT)
                amount = adjustment.as_decimal()
                if amount:
                    self.exchange.adjust_account(adjustment)
                    self.funding[symbol] += amount
                    if amount > 0:
                        self.received[symbol] += amount
                    else:
                        self.paid[symbol] -= amount
                    strategy.cycle_pnl[side] += float(amount)
        self.marks[data.bar_type.instrument_id] = data.close

    def process(self, ts_now):
        pass

    def sample_equity(self):
        account = self.exchange.get_account()
        cash = account.balance_total(USDT).as_decimal()
        positions = self.exchange.cache.positions_open()
        self.margin_audit.sample(self.timestamp, cash, positions, self.strategies)
        unrealized = sum((p.unrealized_pnl(self.marks[p.instrument_id]).as_decimal() for p in positions), Decimal(0))
        self.equity = float(cash + unrealized)
        if self.sizing is not None and self.timestamp > self.margin_audit.start_ns:
            self.sizing.settle(self, cash, positions)
            self.sizing.update(self.strategies, self.margin_audit.end_equity)
        self.minimum = min(self.minimum, self.equity)
        self.peak = max(self.peak, self.equity)
        drawdown = self.peak - self.equity
        self.max_drawdown_u = max(self.max_drawdown_u, drawdown)
        if self.peak > 0:
            self.max_drawdown = max(self.max_drawdown, drawdown / self.peak)

    def log_diagnostics(self, logger):
        pass

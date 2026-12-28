"""Minute mark-risk sampling and separate trade bars for stop execution."""
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
import json
from urllib.parse import urlencode
from urllib.request import urlopen

from nautilus_trader.model.data import Bar, BarType

from app.baseline import utc
from app.replay_margin import maintenance

MINUTE_MS = 60_000


@lru_cache(maxsize=32)
def minute_klines(symbol, start, end, kind):
    cursor = start
    result = []
    while cursor < end:
        query = urlencode(dict(symbol=symbol, interval="1m", startTime=cursor, endTime=end-1, limit=1000))
        with urlopen(f"https://fapi.binance.com/fapi/v1/{kind}?{query}", timeout=25) as response:
            rows = json.load(response)
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"Missing minute {kind} for {symbol}")
        for row in rows:
            if row[0] != cursor or row[6] + 1 != cursor + MINUTE_MS:
                raise ValueError(f"Nonconsecutive minute {kind} for {symbol} at {cursor}")
            result.append(row)
            cursor += MINUTE_MS
    if cursor != end:
        raise ValueError(f"Incomplete minute {kind} for {symbol}")
    return result


class MinuteRisk:
    def __init__(self, pathname, stop_limit):
        window = json.loads(pathname.read_text())
        self.start, self.end = (int(datetime.fromisoformat(window[k]).timestamp() * 1000)
                                for k in ("start", "end_exclusive"))
        if self.start >= self.end or any(value % MINUTE_MS for value in (self.start, self.end)):
            raise ValueError("Minute risk window requires aligned dates")
        self.stop_limit = stop_limit
        self.marks = {}
        self.prior = None
        self.samples = self.breaches = 0
        self.min_headroom = self.min_equity = float("inf")
        self.first_breach = None

    def bar_data(self, symbol, instrument):
        rows = minute_klines(symbol, self.start, self.end, "markPriceKlines")
        self.marks[symbol] = {(row[6]+1)*1_000_000: Decimal(row[4]) for row in rows}
        bar_type = BarType.from_str(f"{instrument.id}-1-MINUTE-LAST-EXTERNAL")
        bars = []
        for row in minute_klines(symbol, self.start, self.end, "klines"):
            prices = [instrument.make_price(value) for value in map(Decimal, row[1:5])]
            timestamp = (row[6]+1)*1_000_000
            bars.append(Bar(bar_type, *prices, instrument.make_qty(Decimal(row[5])), timestamp, timestamp))
        return bar_type, bars

    def before_timestamp(self, ts, exchange, audit, strategies):
        if self.prior == ts:
            return
        if self.prior is not None:
            self.sample(self.prior, exchange, audit, strategies)
        self.prior = ts if self.start * 1_000_000 < ts <= self.end * 1_000_000 else None

    def sample(self, ts, exchange, audit, strategies):
        by_id = {s.instrument.id: (symbol,s.instrument) for symbol,s in strategies.items()}
        positions = exchange.cache.positions_open()
        from nautilus_trader.model.currencies import USDT
        wallet = exchange.get_account().balance_total(USDT).as_decimal()
        unrealized = required = Decimal(0)
        for position in positions:
            symbol,instrument = by_id[position.instrument_id]
            mark = self.marks[symbol][ts]
            unrealized += position.unrealized_pnl(instrument.make_price(mark)).as_decimal()
            required += maintenance(position.quantity.as_decimal() * mark, audit.tiers[symbol])
        equity = float(wallet + unrealized)
        headroom = equity - float(required)
        self.samples += 1
        self.min_equity = min(equity, self.min_equity)
        self.min_headroom = min(headroom, self.min_headroom)
        audit.peak_equity = max(audit.peak_equity, equity)
        drawdown = 100 * (audit.peak_equity - equity) / audit.peak_equity
        if headroom <= 0:
            self.breaches += 1
            if self.first_breach is None:
                self.first_breach = dict(timestamp=utc(ts//1_000_000), equity=equity, headroom=headroom)
        if self.stop_limit is not None and positions and audit.portfolio_stop is None and drawdown >= self.stop_limit:
            audit.portfolio_stop = dict(timestamp=utc(ts//1_000_000), equity=equity,
                                       drawdown_pct=drawdown, maintenance_headroom=headroom,
                                       positions=len(positions), resolution="1m")

    def report(self):
        expected = (self.end-self.start)//MINUTE_MS
        if self.samples != expected:
            raise RuntimeError(f"Minute audit only sampled {self.samples} of {expected} marks")
        return dict(start=utc(self.start), end_exclusive=utc(self.end), samples=self.samples,
                    minimum_equity=self.min_equity, minimum_headroom=self.min_headroom,
                    breach_minutes=self.breaches, first_breach=self.first_breach)

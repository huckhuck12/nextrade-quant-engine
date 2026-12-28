"""Mark-to-market cross-margin diagnostics using a Binance tier snapshot."""
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from math import isfinite
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from app.baseline import HOUR, utc


@lru_cache(maxsize=32)
def mark_closes(symbol, start_ms, end_ms, minutes=60):
    step = minutes * 60000
    cursor = start_ms
    closes = {}
    while cursor < end_ms:
        query = urlencode(dict(symbol=symbol, interval={5: "5m", 15: "15m", 60: "1h"}[minutes], startTime=cursor,
                               endTime=end_ms - 1, limit=1000))
        with urlopen(f"https://fapi.binance.com/fapi/v1/markPriceKlines?{query}", timeout=30) as response:
            rows = json.load(response)
        if not isinstance(rows, list) or not rows:
            break
        for row in rows:
            if row[0] != cursor or row[6] + 1 != cursor + step:
                raise ValueError(f"Unaligned mark-price data for {symbol}")
            price = Decimal(row[4])
            if not price.is_finite() or price <= 0:
                raise ValueError(f"Invalid mark price for {symbol}")
            cursor += step
            closes[cursor * 1_000_000] = (price, Decimal(row[2]), Decimal(row[3]))
    if cursor != end_ms:
        raise ValueError(f"Incomplete mark-price data for {symbol}")
    return closes


def maintenance(notional, tiers):
    for tier in tiers:
        if Decimal(str(tier["notionalFloor"])) <= notional < Decimal(str(tier["notionalCap"])):
            return max(Decimal(0), notional * Decimal(str(tier["maintMarginRatio"])) - Decimal(str(tier["cum"])))
    raise ValueError(f"Open notional {notional} falls outside the Binance tier ranges")


class CrossMarginAudit:
    def __init__(self, initial_cash, leverage, start_ms, end_ms, symbols, stress=False, stop_drawdown_pct=None, minutes=60,
                 take_profit_equity=None, take_profit_min_withdrawn=0):
        self.minutes = minutes
        self.stress = stress
        if stop_drawdown_pct is not None and not 0 < stop_drawdown_pct < 100:
            raise ValueError("Portfolio drawdown stop must be between 0 and 100 percent")
        self.stop_drawdown_pct = stop_drawdown_pct
        self.portfolio_stop = None
        if take_profit_equity is not None and (not isfinite(take_profit_equity) or take_profit_equity <= initial_cash):
            raise ValueError("Account take-profit equity must exceed initial cash")
        self.take_profit_equity = take_profit_equity
        if not isfinite(take_profit_min_withdrawn) or take_profit_min_withdrawn < 0:
            raise ValueError("Account take-profit withdrawal prerequisite must be nonnegative")
        self.take_profit_min_withdrawn = take_profit_min_withdrawn
        self.payout_pending = None
        self.withdrawn = 0.0
        self.first_maintenance_breach = None
        self.stop_on_maintenance = False
        self.first_equity_targets = {}
        self.first_wealth_targets = {}
        self.initial_cash = float(initial_cash)
        snapshot = json.loads(Path("/app/data/binance-margin-tiers.json").read_text())
        self.tiers = snapshot["brackets"]
        scoped = Path("/app/data/binance-usdt-candidate-tiers.json")
        if any(symbol not in self.tiers for symbol in symbols) and scoped.is_file():
            self.tiers.update(json.loads(scoped.read_text())["brackets"])
        if any(symbol not in self.tiers for symbol in symbols):
            raise ValueError("Missing scoped Binance tiers for a replay symbol")
        self.weekly = {}
        self.checked_at = snapshot["checked_at"]
        self.leverage = Decimal(str(leverage))
        self.marks = {symbol: mark_closes(symbol, start_ms, end_ms, minutes) for symbol in symbols}
        self.start_ns = start_ms * 1_000_000
        self.last_timestamp = None
        self.end_ns = end_ms * 1_000_000
        self.intrabar_checks = self.intrabar_breaches = 0
        self.intrabar_headroom = self.independent_shock_headroom = float(initial_cash)
        self.shocks = {move: float(initial_cash) for move in (-40, -30, -20, -10, 10, 20, 30, 40)}
        self.headroom = self.min_free_margin = self.end_equity = float(initial_cash)
        self.minimum_equity = self.peak_equity = self.end_equity
        self.peak_required_maintenance = self.max_drawdown = 0.0
        self.breach_hours = self.negative_free_margin_hours = self.hours = 0
        self.initial_margin_utilization_sum = 0.0
        self.initial_margin_utilization_samples = 0
        self.active_symbol_sum = 0

    def sample(self, timestamp, wallet, positions, strategies):
        if timestamp <= self.start_ns or timestamp == self.last_timestamp:
            return
        instrument_map = {strategy.instrument.id: (symbol, strategy.instrument) for symbol, strategy in strategies.items()}
        unrealized = required_initial = required_maintenance = Decimal(0)
        open_legs = []
        for position in positions:
            symbol, instrument = instrument_map[position.instrument_id]
            mark = self.marks[symbol][timestamp][0]
            notional = position.quantity.as_decimal() * mark
            pnl = position.unrealized_pnl(instrument.make_price(mark)).as_decimal()
            unrealized += pnl
            open_legs.append(dict(symbol=symbol, side=position.side.name, mark=float(mark),
                                  notional=float(notional), unrealized=float(pnl)))
            required_maintenance += maintenance(notional, self.tiers[symbol])
            required_initial += notional / self.leverage
        equity = float(wallet + unrealized)
        headroom = equity - float(required_maintenance)
        if self.first_maintenance_breach is None and headroom > 0:
            for multiple in (2, 5, 10):
                if equity >= multiple * self.initial_cash:
                    self.first_equity_targets.setdefault(str(multiple), utc(timestamp // 1_000_000))
                if equity + self.withdrawn >= multiple * self.initial_cash:
                    self.first_wealth_targets.setdefault(str(multiple), utc(timestamp // 1_000_000))
        free_margin = equity - float(required_initial)
        breached = headroom <= 0 and (bool(positions) or equity < 0)
        if breached and self.first_maintenance_breach is None:
            self.first_maintenance_breach = dict(timestamp=utc(timestamp // 1_000_000),
                equity=round(equity, 8), wallet=float(wallet), maintenance=float(required_maintenance),
                headroom=round(headroom, 8), positions=open_legs)
        timestamp_utc=datetime.fromtimestamp((timestamp-1)//10**9,timezone.utc)
        monday=(timestamp_utc-timedelta(days=timestamp_utc.weekday())).date().isoformat()
        week=self.weekly.setdefault(monday,dict(open_equity=self.end_equity,last_equity=equity,
                                              minimum_equity=equity,minimum_headroom=headroom,breach_hours=0))
        week["last_equity"]=equity
        week["minimum_equity"]=min(week["minimum_equity"],equity)
        week["minimum_headroom"]=min(week["minimum_headroom"],headroom)
        week["breach_hours"]+=int(breached)
        active_symbols=len({position.instrument_id for position in positions})
        week["peak_active_symbols"]=max(week.get("peak_active_symbols",0),active_symbols)
        self.active_symbol_sum += active_symbols
        if equity > 0:
            self.initial_margin_utilization_sum += 100 * float(required_initial) / equity
            self.initial_margin_utilization_samples += 1
        self.end_equity = equity
        self.minimum_equity = min(equity, self.minimum_equity)
        self.peak_equity = max(equity, self.peak_equity)
        drawdown_pct = 100 * (self.peak_equity - equity) / self.peak_equity if self.peak_equity > 0 else 0
        self.max_drawdown = max(self.max_drawdown, drawdown_pct)
        if (self.stop_drawdown_pct is not None and self.portfolio_stop is None and positions
                and drawdown_pct >= self.stop_drawdown_pct):
            self.portfolio_stop = dict(timestamp=utc(timestamp // 1_000_000),
                                       equity=round(equity, 8), drawdown_pct=drawdown_pct,
                                       maintenance_headroom=round(headroom, 8), positions=len(positions), reason="drawdown")
        if self.stop_on_maintenance and headroom <= 0 and positions and self.portfolio_stop is None:
            self.portfolio_stop = dict(timestamp=utc(timestamp // 1_000_000), equity=round(equity, 8),
                                       drawdown_pct=drawdown_pct, maintenance_headroom=round(headroom, 8),
                                       positions=len(positions), reason="maintenance_breach")
        if (self.take_profit_equity is not None and self.portfolio_stop is None and headroom > 0
                and equity >= self.take_profit_equity and self.withdrawn + 1e-8 >= self.take_profit_min_withdrawn):
            self.portfolio_stop = dict(timestamp=utc(timestamp // 1_000_000), equity=round(equity, 8),
                                       positions=len(positions), reason="account_take_profit")
        self.headroom = min(self.headroom, headroom)
        self.min_free_margin = min(self.min_free_margin, free_margin)
        self.peak_required_maintenance = max(self.peak_required_maintenance, float(required_maintenance))
        self.breach_hours += int(breached)
        self.negative_free_margin_hours += int(free_margin < 0)
        self.hours += 1
        self.last_timestamp = timestamp
        if self.stress:
            self.stress_sample(timestamp, wallet, positions, instrument_map)

    def stress_sample(self, timestamp, wallet, positions, instrument_map):
        by_symbol = {}
        for position in positions:
            symbol, instrument = instrument_map[position.instrument_id]
            by_symbol.setdefault(symbol, []).append((position, instrument))

        def headroom_at(legs, price, symbol):
            total = Decimal(0)
            for position, instrument in legs:
                mark = instrument.make_price(price)
                total += position.unrealized_pnl(mark).as_decimal()
                total -= maintenance(position.quantity.as_decimal() * price, self.tiers[symbol])
            return total

        for move in self.shocks:
            factor = Decimal(100 + move) / 100
            headroom = wallet + sum(headroom_at(legs, self.marks[symbol][timestamp][0] * factor, symbol)
                                    for symbol, legs in by_symbol.items())
            self.shocks[move] = min(self.shocks[move], float(headroom))
        opposite_moves = wallet + sum(
            min(headroom_at(legs, self.marks[symbol][timestamp][0] * Decimal(factor), symbol)
                for factor in ("0.70", "1.30")) for symbol, legs in by_symbol.items())
        self.independent_shock_headroom = min(self.independent_shock_headroom, float(opposite_moves))
        following = timestamp + self.minutes * 60000 * 1_000_000
        if following > self.end_ns:
            return
        adverse = wallet
        for symbol, legs in by_symbol.items():
            _, high, low = self.marks[symbol][following]
            adverse += min(headroom_at(legs, high, symbol), headroom_at(legs, low, symbol))
        self.intrabar_checks += 1
        self.intrabar_headroom = min(self.intrabar_headroom, float(adverse))
        self.intrabar_breaches += int(adverse <= 0)

    def report(self):
        return dict(basis=f"{self.minutes}m Binance mark closes; current account tiers; diagnostic only",
                    tiers_checked_at=self.checked_at, sampled_hours=self.hours,
                    final_equity=round(self.end_equity, 8), minimum_equity=round(self.minimum_equity, 8),
                    max_drawdown_pct=round(self.max_drawdown, 8),
                    minimum_maintenance_headroom=round(self.headroom, 8),
                    peak_maintenance_margin=round(self.peak_required_maintenance, 8),
                    average_initial_margin_utilization_pct=round(self.initial_margin_utilization_sum / max(1, self.initial_margin_utilization_samples), 8),
                    average_active_symbols=round(self.active_symbol_sum / max(1, self.hours), 8),
                    peak_active_symbols=max((week.get("peak_active_symbols", 0) for week in self.weekly.values()), default=0),
                    minimum_estimated_free_margin=round(self.min_free_margin, 8),
                    maintenance_breach_hours=self.breach_hours,
                    first_maintenance_breach=self.first_maintenance_breach,
                    first_equity_targets=self.first_equity_targets,
                    first_wealth_targets=self.first_wealth_targets,
                    withdrawn=round(self.withdrawn, 8), total_wealth=round(self.end_equity + self.withdrawn, 8),
                    negative_free_margin_hours=self.negative_free_margin_hours,
                    adverse_hour_slices=self.intrabar_checks,
                    independent_30pct_shock_headroom=round(self.independent_shock_headroom, 8)
                    if self.stress else None,
                    adverse_hour_breach_upper_bound_count=self.intrabar_breaches,
                    adverse_hour_min_headroom=round(self.intrabar_headroom, 8) if self.stress else None,
                    common_shock_min_headroom={move: round(value, 8) for move, value in self.shocks.items()}
                    if self.stress else None)

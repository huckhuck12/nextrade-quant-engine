"""Forward-only virtual execution on Binance public USD-M market data."""
import fcntl
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import websocket
from app import replay as r
from app.replay_margin import maintenance
from app.weekly_rotation import POOL, DATA, inputs, rank, get

HOUR = 3600000
ROOT = DATA / "paper-aggressive"
CONFIG = DATA / "survival-configs/survival-side200.json"


def week(ms):
    dt = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return (dt - timedelta(days=dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def choose(ms, specs, config):
    cutoff = week(ms)
    rows = rank(cutoff, specs, inputs(POOL, cutoff, cutoff), config)
    symbols = [row["symbol"] for row in rows[:5]]
    if len(symbols) != 5:
        raise ValueError("Insufficient eligible contracts")
    return dict(start=cutoff.isoformat(), symbols=symbols)


def save(name, value):
    target = ROOT / name
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(value, default=str))
    temp.replace(target)


def initialize():
    config = json.loads(CONFIG.read_text())
    specs = r.exchange_info()
    now = get("time")["serverTime"]
    end = now // HOUR * HOUR
    selection = choose(now, specs, config)
    bars = {s: r.candles(s, end - 14 * 24 * HOUR, end) for s in POOL}
    fees, checked, proxies = r.account_fees(POOL)
    return dict(config=config, specs={s: specs[s] for s in POOL}, end=end, bars=bars,
                selection=selection, fees=fees, checked=checked, proxies=proxies)


class Account(r.ReplayAccount):
    def sample_equity(self):
        cash = self.exchange.get_account().balance_total(r.USDT).as_decimal()
        equity = cash
        required = Decimal(0)
        for position in self.exchange.cache.positions_open():
            symbol = self.by_id[position.instrument_id]
            instrument = self.strategies[symbol].instrument
            mark = self.mark_prices[symbol]
            equity += position.unrealized_pnl(instrument.make_price(mark)).as_decimal()
            required += maintenance(position.quantity.as_decimal() * mark, self.margin_audit.tiers[symbol])
        self.wallet_balance = float(cash)
        self.unrealized_pnl = float(equity-cash)
        self.equity = float(equity)
        if self.sizing is not None:
            self.sizing.update(self.strategies, self.equity)
        self.peak = max(self.peak, self.equity)
        self.max_drawdown = max(self.max_drawdown, 1 - self.equity / self.peak)
        self.headroom = float(equity - required)
        audit = self.margin_audit
        if audit.portfolio_stop is None and (self.headroom <= 0 or 100 * (1 - self.equity / self.peak) >= audit.stop_drawdown_pct):
            audit.portfolio_stop = dict(timestamp=self.timestamp, equity=self.equity, headroom=self.headroom)


class Paper:
    def __init__(self, initial):
        self.initial = initial
        self.end = initial["end"]
        self.selection = initial["selection"]
        save("rules.json", initial["config"])
        rules = r.load_config(ROOT / "rules.json")
        risk = initial["config"]["risk"]
        exposure = r.PortfolioExposure(risk["gross_exposure_limit"], risk["net_exposure_limit"])
        audit = r.CrossMarginAudit(rules.initial_cash, rules.leverage, self.end, self.end, POOL,
                                   stop_drawdown_pct=float(risk["max_drawdown_pct"]))
        self.account = Account(rules.initial_cash, audit)
        if initial["config"].get("sizing"):
            from app.sizing import Sizing
            self.account.sizing = Sizing(rules, initial["config"]["sizing"], exposure)
        self.account.mark_prices = {s: Decimal(initial["bars"][s][-1][4]) for s in POOL}
        self.account.headroom = float(rules.initial_cash)
        self.account.by_id = {}
        self.engine = r.BacktestEngine(r.BacktestEngineConfig(logging=r.LoggingConfig(log_level="ERROR")))
        self.engine.add_venue(venue=r.Venue("BINANCE"), oms_type=r.OmsType.HEDGING,
                              account_type=r.AccountType.MARGIN, base_currency=r.USDT,
                              starting_balances=[r.Money(rules.initial_cash, r.USDT)],
                              default_leverage=Decimal(str(rules.leverage)), modules=[self.account])
        self.strategies = {}
        self.schedule = self.universe()
        for i, symbol in enumerate(POOL, 1):
            instrument = r.make_instrument(initial["specs"][symbol], rules, initial["fees"][symbol])
            self.engine.add_instrument(instrument)
            self.account.by_id[instrument.id] = symbol
            hourly = r.BarType.from_str(f"{instrument.id}-1-HOUR-LAST-EXTERNAL")
            strategy = r.NexTradeReplayStrategy(instrument, hourly, rules, self.end * 1000000,
                                                 f"{i:03}", audit, exposure)
            strategy.protection_bar = r.BarType.from_str(f"{instrument.id}-1-SECOND-LAST-EXTERNAL")
            strategy.weekly_universe = self.schedule
            self.engine.add_strategy(strategy)
            self.strategies[symbol] = strategy
        self.account.strategies = exposure.strategies = self.schedule.strategies = self.strategies
        if self.account.sizing is not None:
            self.account.sizing.update(self.strategies, rules.initial_cash)
        self.run(self.hourly(initial["bars"]))
        self.last = self.end
        self.entry_hour = None

    def universe(self):
        save("universe.json", dict(max_symbols=5, weeks=[self.selection]))
        return r.WeeklyUniverse(ROOT / "universe.json")

    def hourly(self, rows):
        bars = []
        for symbol, values in rows.items():
            strategy = self.strategies[symbol]
            ins = strategy.instrument
            for row in values:
                prices = [ins.make_price(float(x)) for x in row[1:5]]
                stamp = (row[6] + 1) * 1000000
                bars.append(r.Bar(strategy.bar_type, *prices, ins.make_qty(float(row[5])), stamp, stamp))
        return bars

    def run(self, bars):
        if bars:
            self.engine.add_data(bars)
            self.engine.run(streaming=True)
            self.engine.clear_data()
            self.account.sample_equity()

    def held(self):
        return {s for s, st in self.strategies.items() if any(p.legs for p in st.sides.values())}

    def apply(self, event):
        ms = event["ms"]
        if ms <= self.last:
            raise ValueError("Out of order market event")
        self.last = ms
        account = self.account
        account.mark_prices.update({s: Decimal(v) for s, v in event["marks"].items()})
        account.timestamp = ms * 1000000
        account.sample_equity()
        if "hours" in event:
            if "selection" in event:
                self.selection = event["selection"]
                self.schedule = self.universe()
                self.schedule.strategies = self.strategies
                for strategy in self.strategies.values():
                    strategy.weekly_universe = self.schedule
            account.events.extend((t, s, Decimal(rate), Decimal(mark)) for t, s, rate, mark in event["funding"])
            if event["gap"]:
                for strategy in self.strategies.values():
                    strategy.start_ns = ms * 1000000
            self.run(self.hourly(event["hours"]))
            self.end = ms
            if not event["gap"]:
                self.entry_hour = ms
        else:
            bars = []
            for index, (symbol, value) in enumerate(event["trades"]):
                strategy = self.strategies[symbol]
                ins = strategy.instrument
                price = ins.make_price(Decimal(value))
                stamp = ms * 1000000 + index
                bars.append(r.Bar(strategy.protection_bar, price, price, price, price,
                                  ins.make_qty(1), stamp, stamp))
            if event.get("startup"):
                self.entry_hour = self.end
                for strategy in self.strategies.values():
                    strategy.startup_entry = True
            try:
                self.run(bars)
            finally:
                if event.get("startup"):
                    for strategy in self.strategies.values():
                        strategy.startup_entry = False
        if account.margin_audit.portfolio_stop and self.held():
            print("STOP pending close", self.held())

    def status(self):
        account = self.account
        positions = {s: {side: [(leg.price, leg.amount) for leg in p.legs]
                         for side, p in self.strategies[s].sides.items() if p.legs} for s in self.held()}
        return dict(mode="aggressive-paper", utc=datetime.now(timezone.utc).isoformat(),
                    selection=self.selection, last_hour=self.end, last_event=self.last,
                    wallet_balance=account.wallet_balance, unrealized_pnl=account.unrealized_pnl, initial_cash=self.initial["config"]["initial_cash"], equity=account.equity, peak=account.peak, drawdown=account.max_drawdown,
                    headroom=account.headroom, stop=account.margin_audit.portfolio_stop,
                    positions=positions, funding=account.funding, fee_proxies=self.initial["proxies"],
                    orders=len(self.engine.cache.orders()), marks=account.mark_prices)


def weekly_message(selection):
    return "周榜 " + selection["start"][:10] + " UTC " + " / ".join(selection["symbols"])


def enqueue(db, ms, messages):
    stamp = datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=8)))
    text = f"NexTrade 激进模拟 {stamp:%Y-%m-%d %H:%M:%S} 北京时间\n" + "\n".join(messages)
    db.execute("INSERT OR IGNORE INTO notifications VALUES (?,?,0)", (ms, text))


def record(db, paper, event):
    with db:
        db.execute("INSERT INTO events VALUES (?,?)", (event["ms"], json.dumps(event)))
        for strategy in paper.strategies.values():
            strategy.paper_fills = []
        paper.apply(event)
        messages = []
        if "selection" in event:
            messages.append(weekly_message(paper.selection))
        for strategy in paper.strategies.values():
            for symbol, side, kind, price, size in strategy.paper_fills:
                action = {"entry":"开仓", "add":"加仓", "burn":"燃烧减仓", "aggregate_tp":"聚合止盈", "position_stop":"单仓止损", "portfolio_stop":"全仓止损"}.get(kind, kind)
                direction = "多" if side == "long" else "空"
                remaining = strategy.sides[side].amount
                if kind not in ("entry", "add"):
                    action += "平仓" if not remaining else "减仓" if kind != "burn" else ""
                messages.append(f"{symbol} {direction} {action} 成交 {size:g} @ {price:g} 剩余 {remaining:g}")
        if messages:
            enqueue(db, event["ms"], messages)
    save("status.json", paper.status())


def catch_up(db, paper, now, marks, gap):
    while paper.end + HOUR <= now:
        end = paper.end + HOUR
        hours = {s: r.candles(s, paper.end, end) for s in POOL}
        funding = []
        for s in paper.held():
            for row in get("fundingRate", symbol=s, startTime=paper.end+1, endTime=end):
                funding.append([int(row["fundingTime"])*1000000, s, row["fundingRate"], row["markPrice"]])
        event = dict(ms=end, marks=marks, hours=hours, funding=sorted(funding), gap=gap)
        if week(end).isoformat() != paper.selection["start"]:
            event["selection"] = choose(end, paper.initial["specs"], paper.initial["config"])
        record(db, paper, event)
        print("hour", paper.status())


def restore(db):
    path = ROOT / "initial.json"
    if not path.exists():
        save(path.name, initialize())
    initial = json.loads(path.read_text())
    if initial["proxies"]:
        fees, checked, proxies = r.account_fees(POOL)
        if fees != initial["fees"] and db.execute("SELECT 1 FROM events LIMIT 1").fetchone():
            raise RuntimeError("Fee mismatch in existing event history")
        initial.update(fees=fees, checked=checked, proxies=proxies)
        save(path.name, initial)
    paper = Paper(initial)
    for row, in db.execute("SELECT payload FROM events ORDER BY ms"):
        paper.apply(json.loads(row))
    print("restored", paper.status())
    return paper


def stream(db, paper):
    streams = "/".join(f"{s.lower()}@{kind}" for s in POOL for kind in ("aggTrade", "markPrice@1s"))
    socket = websocket.create_connection("wss://fstream.binance.com/market/stream?streams=" + streams, timeout=10)
    marks, seen, trades, prices = {}, {}, [], {}
    latest = {}
    last_flush = last_log = time.monotonic()
    ready = False
    try:
        while True:
            item = json.loads(socket.recv())["data"]
            symbol, stamp = item["s"], item["E"]
            if item["e"] == "markPriceUpdate":
                marks[symbol] = item["p"]
                seen[symbol] = stamp
            elif item["e"] == "aggTrade" and symbol in paper.held():
                if prices.get(symbol) != item["p"]:
                    trades.append([symbol, item["p"]])
                    prices[symbol] = item["p"]
            if item["e"] == "aggTrade":
                latest[symbol] = (stamp, item["p"])
            if len(marks) != len(POOL):
                if time.monotonic() - last_flush > 20:
                    raise ConnectionError("Incomplete mark stream")
                continue
            if stamp - min(seen.values()) > 10000:
                raise ConnectionError("Stale mark stream")
            if not ready:
                catch_up(db, paper, stamp, marks, gap=True)
                if paper.entry_hour != paper.end and not paper.held() and not paper.account.margin_audit.portfolio_stop:
                    selected = paper.selection["symbols"]
                    if any(s not in latest or stamp - latest[s][0] > 15000 for s in selected):
                        continue
                    if stamp <= paper.last:
                        continue
                    event = dict(ms=stamp, marks=marks, startup=True,
                                 trades=[[s, latest[s][1]] for s in POOL if s in selected])
                    record(db, paper, event)
                    print("startup entry", paper.end, sorted(paper.held()))
                ready = True
                print("connected", len(marks), "mark streams", paper.selection)
            if stamp >= paper.end + HOUR:
                catch_up(db, paper, stamp, marks, gap=stamp > paper.end + HOUR + 10000)
                prices.clear()
            now = time.monotonic()
            if now - last_flush < 0.25 and not trades:
                continue
            last_flush = now
            if stamp <= paper.last:
                continue
            if paper.held():
                record(db, paper, dict(ms=stamp, marks=marks, trades=trades))
            else:
                paper.account.mark_prices.update({s: Decimal(v) for s, v in marks.items()})
            trades = []
            if now - last_log >= 30:
                last_log = now
                status = paper.status()
                status.update(feed_ms=stamp, mark_streams=len(marks))
                save("status.json", status)
                print("heartbeat", stamp, "equity", status["equity"], "held", sorted(paper.held()))
    finally:
        socket.close()


def main():
    ROOT.mkdir(exist_ok=True)
    with (ROOT / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(ROOT / "events.sqlite")
        db.execute("CREATE TABLE IF NOT EXISTS events(ms INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS notifications(ms INTEGER PRIMARY KEY, text TEXT, sent INTEGER)")
        paper = restore(db)
        with db:
            enqueue(db, paper.initial["end"], [weekly_message(paper.initial["selection"])])
        while True:
            try:
                stream(db, paper)
            except (websocket.WebSocketException, ConnectionError, TimeoutError) as error:
                print("feed interrupted", error)
                time.sleep(3)


if __name__ == "__main__":
    main()

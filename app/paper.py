"""Forward-only virtual execution on Binance public USD-M market data."""
import argparse
from functools import partial
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import websocket
from app import replay as r
from app.replay_margin import maintenance, mark_closes
from app.weekly_rotation import POOL, DATA, inputs, rank, get
from app.select_binance import alternative_score

HOUR = 3600000
ROOT = DATA / "paper-aggressive"
CONFIG = DATA / "survival-configs/survival-side200.json"


def week(ms):
    dt = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return (dt - timedelta(days=dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def rotation_cutoff(ms, config):
    days = int(config.get("paper", {}).get("rotation_days", 7))
    if days == 7:
        return week(ms)
    anchor = datetime(2026, 5, 11, tzinfo=timezone.utc)
    now = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return anchor + timedelta(days=((now-anchor).days // days)*days)


def paper_config(path):
    config = json.loads(path.read_text(encoding="utf-8"))
    if "base" in config:
        base = json.loads((path.parent / config.pop("base")).read_text(encoding="utf-8"))
        for key, value in config.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                base[key].update(value)
            else:
                base[key] = value
        config = base
    settings = config.get("paper", {})
    if settings.get("rotation_days", 7) not in (1, 3, 7) or not 1 <= settings.get("max_symbols", 5) <= len(POOL):
        raise ValueError("Invalid paper rotation settings")
    if settings.get("score_profile", "baseline") not in ("baseline", "reversal", "risk", "report_fit") or config.get("timeframe_minutes", 60) not in r.BAR_INTERVALS:
        raise ValueError("Invalid paper score or timeframe")
    return config


def choose(ms, specs, config, equity=None, order_prices=None):
    cutoff = rotation_cutoff(ms, config)
    settings = config.get("paper", {})
    slots = settings.get("max_symbols", 5)
    profile = settings.get("score_profile", "baseline")
    scorer = None if profile == "baseline" else partial(alternative_score, profile=profile)
    pool = POOL
    if settings:
        tiers = json.loads((DATA / "binance-margin-tiers.json").read_text())["brackets"]
        scoped = DATA / "binance-usdt-candidate-tiers.json"
        if scoped.is_file():
            tiers.update(json.loads(scoped.read_text())["brackets"])
        pool = [symbol for symbol in POOL if tiers[symbol][0]["initialLeverage"] >= config["leverage"]]
    ranking_config = dict(config, long_first_margin=min(config["long_first_margin"], config["max_notional_per_side"]/config["leverage"]))
    first_add_equity = None
    if settings and settings.get("require_first_add", True):
        first_add_equity = config["initial_cash"] if equity is None else equity
    rows = rank(cutoff, specs, inputs(pool, cutoff, cutoff), ranking_config, score=scorer,
                first_add_equity=first_add_equity, order_prices=order_prices)
    symbols = [row["symbol"] for row in rows[:slots]]
    if not settings and len(symbols) != slots:
        raise ValueError("Insufficient eligible contracts")
    return dict(start=cutoff.isoformat(), symbols=symbols, scores={row["symbol"]:row["score"] for row in rows[:slots]})


def save(name, value):
    target = ROOT / name
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(value, default=str))
    temp.replace(target)


def initialize():
    config = paper_config(CONFIG)
    specs = r.exchange_info()
    now = get("time")["serverTime"]
    minutes = config.get("timeframe_minutes", 60)
    interval = minutes * 60000
    end = now // interval * interval
    selection = choose(now, specs, config)
    bars = {s: r.candles(s, end - 14 * 24 * HOUR, end, minutes) for s in POOL}
    fees, checked, proxies = r.account_fees(POOL)
    return dict(config=config, specs={s: specs[s] for s in POOL}, end=end, bars=bars,
                selection=selection, fees=fees, checked=checked, proxies=proxies)


class Account(r.ReplayAccount):
    def sample_equity(self):
        cash = self.exchange.get_account().balance_total(r.USDT).as_decimal()
        equity = cash
        required = Decimal(0)
        positions = self.exchange.cache.positions_open()
        for position in positions:
            symbol = self.by_id[position.instrument_id]
            instrument = self.strategies[symbol].instrument
            mark = self.mark_prices[symbol]
            equity += position.unrealized_pnl(instrument.make_price(mark)).as_decimal()
            required += maintenance(position.quantity.as_decimal() * mark, self.margin_audit.tiers[symbol])
        self.wallet_balance = float(cash)
        self.unrealized_pnl = float(equity-cash)
        self.equity = float(equity)
        self.peak = max(self.peak, self.equity)
        drawdown = 1 - self.equity / self.peak if self.peak > 0 else 0
        self.max_drawdown = max(self.max_drawdown, drawdown)
        self.headroom = float(equity - required)
        audit = self.margin_audit
        audit.end_equity, audit.peak_equity = self.equity, self.peak
        audit.max_drawdown = 100 * self.max_drawdown
        reason = None
        if self.headroom <= 0 and (positions or equity < 0):
            reason = "maintenance_breach"
            if audit.first_maintenance_breach is None:
                audit.first_maintenance_breach = dict(timestamp=self.timestamp, equity=self.equity, headroom=self.headroom)
        elif audit.stop_drawdown_pct is not None and 100 * drawdown >= audit.stop_drawdown_pct:
            reason = "drawdown"
        elif (audit.take_profit_equity is not None and self.equity >= audit.take_profit_equity
              and audit.withdrawn + 1e-8 >= audit.take_profit_min_withdrawn):
            reason = "account_take_profit"
        if audit.portfolio_stop is None and reason is not None:
            audit.portfolio_stop = dict(timestamp=self.timestamp, equity=self.equity, headroom=self.headroom, reason=reason)
        if self.sizing is not None:
            if self.sizing.withdrawal_steps and self.timestamp is not None and self.timestamp > audit.start_ns:
                before = audit.withdrawn
                self.sizing.settle(self, cash, positions)
                transferred = audit.withdrawn - before
                self.wallet_balance -= transferred
                self.headroom -= transferred
            self.sizing.update(self.strategies, self.equity)


class Paper:
    strategy_class = r.NexTradeReplayStrategy

    def create_engine(self, rules):
        engine = r.BacktestEngine(r.BacktestEngineConfig(logging=r.LoggingConfig(log_level="ERROR")))
        engine.add_venue(venue=r.Venue("BINANCE"), oms_type=r.OmsType.HEDGING,
                         account_type=r.AccountType.MARGIN, base_currency=r.USDT,
                         starting_balances=[r.Money(rules.initial_cash, r.USDT)],
                         default_leverage=Decimal(str(rules.leverage)), modules=[self.account])
        return engine

    def __init__(self, initial):
        self.initial = initial
        self.end = initial["end"]
        self.selection = initial["selection"]
        self.settings = initial["config"].get("paper", {})
        self.minutes = initial["config"].get("timeframe_minutes", 60)
        self.interval = self.minutes * 60000
        save("rules.json", initial["config"])
        rules = r.load_config(ROOT / "rules.json")
        risk = initial["config"]["risk"]
        exposure = r.PortfolioExposure(risk["gross_exposure_limit"], risk["net_exposure_limit"])
        audit = r.CrossMarginAudit(rules.initial_cash, rules.leverage, self.end, self.end, POOL,
                                   stop_drawdown_pct=float(risk["max_drawdown_pct"]) if risk.get("portfolio_stop_enabled", True) else None,
                                   take_profit_equity=risk.get("account_take_profit_equity"),
                                   take_profit_min_withdrawn=risk.get("account_take_profit_min_withdrawn", 0))
        self.account = Account(rules.initial_cash, audit)
        if initial["config"].get("sizing"):
            from app.sizing import Sizing
            self.account.sizing = Sizing(rules, initial["config"]["sizing"], exposure)
        self.account.mark_prices = {s: Decimal(initial["bars"][s][-1][4]) for s in POOL}
        self.account.headroom = float(rules.initial_cash)
        self.account.by_id = {}
        self.engine = self.create_engine(rules)
        self.strategies = {}
        self.schedule = self.universe()
        for i, symbol in enumerate(POOL, 1):
            instrument = r.make_instrument(initial["specs"][symbol], rules, initial["fees"][symbol])
            self.add_instrument(instrument)
            self.account.by_id[instrument.id] = symbol
            trading_bar = r.trading_bar_type(instrument, self.minutes)
            strategy = self.strategy_class(instrument, trading_bar, rules, self.end * 1000000,
                                                 f"{i:03}", audit, exposure)
            strategy.protection_bar = r.BarType.from_str(f"{instrument.id}-1-SECOND-LAST-EXTERNAL")
            strategy.weekly_universe = self.schedule
            self.add_strategy(strategy)
            self.strategies[symbol] = strategy
        self.account.strategies = exposure.strategies = self.schedule.strategies = self.strategies
        if self.account.sizing is not None:
            self.account.sizing.update(self.strategies, rules.initial_cash)
        self.run(self.hourly(initial["bars"]))
        self.last = self.end
        self.entry_hour = None

    def add_instrument(self, instrument):
        self.engine.add_instrument(instrument)

    def add_strategy(self, strategy):
        self.engine.add_strategy(strategy)

    def universe(self, previous=None):
        selections = [previous, self.selection] if previous is not None else [self.selection]
        save("universe.json", dict(max_symbols=self.settings.get("max_symbols", 5), weeks=selections, allow_empty_weeks=bool(self.settings)))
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
                previous = self.selection
                self.selection = event["selection"]
                self.schedule = self.universe(previous)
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
        return dict(mode=self.settings.get("name", "aggressive-paper"), utc=datetime.now(timezone.utc).isoformat(),
                    selection=self.selection, last_hour=self.end, last_event=self.last,
                    timeframe_minutes=self.minutes, rotation_days=self.settings.get("rotation_days", 7),
                    score_profile=self.settings.get("score_profile", "baseline"),
                    wallet_balance=account.wallet_balance, unrealized_pnl=account.unrealized_pnl, initial_cash=self.initial["config"]["initial_cash"], equity=account.equity, peak=account.peak, drawdown=account.max_drawdown,
                    headroom=account.headroom, stop=account.margin_audit.portfolio_stop,
                    withdrawn=account.margin_audit.withdrawn, total_wealth=account.equity+account.margin_audit.withdrawn,
                    withdrawal_pending=account.margin_audit.payout_pending,
                    withdrawals=account.sizing.payouts if account.sizing is not None else [],
                    positions=positions, funding=account.funding, fee_proxies=self.initial["proxies"],
                    orders=len(self.engine.cache.orders()), marks=account.mark_prices)


def weekly_message(selection):
    return "选币 " + selection["start"][:10] + " UTC " + (" / ".join(selection["symbols"]) or "无符合条件交易对")


def enqueue(db, ms, messages, name="激进模拟"):
    stamp = datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=8)))
    text = f"NexTrade {name} {stamp:%Y-%m-%d %H:%M:%S} 北京时间\n" + "\n".join(messages)
    db.execute("INSERT OR IGNORE INTO notifications VALUES (?,?,0)", (ms, text))


def record(db, paper, event):
    with db:
        db.execute("INSERT INTO events VALUES (?,?)", (event["ms"], json.dumps(event)))
        for strategy in paper.strategies.values():
            strategy.paper_fills = []
        previous_payouts = len(paper.account.sizing.payouts) if paper.account.sizing is not None else 0
        previous_stop = paper.account.margin_audit.portfolio_stop
        paper.apply(event)
        messages = []
        if "selection" in event:
            messages.append(weekly_message(paper.selection))
        if paper.account.sizing is not None:
            for payout in paper.account.sizing.payouts[previous_payouts:]:
                messages.append(f"模拟提款 {payout['amount']:.2f}U，账户剩余权益 {payout['equity']:.2f}U")
        stop = paper.account.margin_audit.portfolio_stop
        if previous_stop is None and stop is not None:
            reason = {"drawdown":"回撤止损", "maintenance_breach":"维持保证金风险", "account_take_profit":"账户达标止盈", "funds_withdrawn":"资金已提出"}.get(stop.get("reason"), "全仓停止")
            messages.append(f"{reason}，触发权益 {stop['equity']:.2f}U")
        for strategy in paper.strategies.values():
            for symbol, side, kind, price, size in strategy.paper_fills:
                action = {"entry":"开仓", "add":"加仓", "burn":"燃烧减仓", "aggregate_tp":"聚合止盈", "position_stop":"单仓止损", "portfolio_stop":"全仓停止", "portfolio_payout":"提款平仓"}.get(kind, kind)
                direction = "多" if side == "long" else "空"
                remaining = strategy.sides[side].amount
                if kind not in ("entry", "add"):
                    action += "平仓" if not remaining else "减仓" if kind != "burn" else ""
                messages.append(f"{symbol} {direction} {action} 成交 {size:g} @ {price:g} 剩余 {remaining:g}")
        if messages:
            enqueue(db, event["ms"], messages, paper.settings.get("name", "激进模拟"))
    save("status.json", paper.status())


def record_raw(db, sequence, item):
    db.execute(
        "INSERT INTO raw_events(sequence, ms, kind, symbol, payload) VALUES (?, ?, ?, ?, ?)",
        (sequence, int(item["E"]), item["e"], item["s"], json.dumps(item, separators=(",", ":"))),
    )


def catch_up(db, paper, now, marks, gap):
    while paper.end + paper.interval <= now:
        end = paper.end + paper.interval
        hours = {s: r.candles(s, paper.end, end, paper.minutes) for s in POOL}
        funding = []
        for s in paper.held():
            for row in get("fundingRate", symbol=s, startTime=paper.end+1, endTime=end):
                funding.append([int(row["fundingTime"])*1000000, s, row["fundingRate"], row["markPrice"]])
        event_marks = marks
        if gap and paper.settings:
            event_marks = {s: str(mark_closes(s, paper.end, end, paper.minutes)[end*1000000][0]) for s in POOL}
        event = dict(ms=end, marks=event_marks, hours=hours, funding=sorted(funding), gap=gap)
        if rotation_cutoff(end, paper.initial["config"]).isoformat() != paper.selection["start"]:
            prices = {symbol: bars[-1][4] for symbol, bars in hours.items()}
            event["selection"] = choose(end, paper.initial["specs"], paper.initial["config"],
                                        equity=paper.account.equity, order_prices=prices)
        record(db, paper, event)
        print("bar", paper.status())


def restore(db, paper_class=Paper):
    path = ROOT / "initial.json"
    if not path.exists():
        save(path.name, initialize())
    initial = json.loads(path.read_text())
    current_config = paper_config(CONFIG)
    if initial["config"].get("paper") and initial["config"] != current_config:
        persisted = json.loads(json.dumps(initial["config"]))
        candidate = json.loads(json.dumps(current_config))
        persisted.get("paper", {}).pop("score_profile", None)
        candidate.get("paper", {}).pop("score_profile", None)
        if persisted != candidate:
            raise RuntimeError("Persisted paper profile differs from its configuration")
        initial["config"] = current_config
        save(path.name, initial)
    if initial["proxies"]:
        fees, checked, proxies = r.account_fees(POOL)
        if fees != initial["fees"] and db.execute("SELECT 1 FROM events LIMIT 1").fetchone():
            raise RuntimeError("Fee mismatch in existing event history")
        initial.update(fees=fees, checked=checked, proxies=proxies)
        save(path.name, initial)
    paper = paper_class(initial)
    for row, in db.execute("SELECT payload FROM events ORDER BY ms"):
        paper.apply(json.loads(row))
    print("restored", paper.status())
    save("status.json", paper.status())
    return paper


def warm_restore(paper_class):
    """Replay in a private directory while the previous process owns the journal."""
    global ROOT
    from tempfile import TemporaryDirectory
    from contextlib import closing

    source = ROOT
    initial = json.loads((source / "initial.json").read_text())
    if initial["config"] != paper_config(CONFIG):
        raise RuntimeError("Warm restore requires the saved configuration")
    uri = (source / "events.sqlite").resolve().as_uri() + "?mode=ro"
    with TemporaryDirectory() as tmp, closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        ROOT = Path(tmp)
        try:
            bot = paper_class(initial)
            count = 0
            while True:
                rows = db.execute("SELECT payload FROM events WHERE ms>? ORDER BY ms LIMIT 10000",
                                  (bot.last,)).fetchall()
                for row, in rows:
                    bot.apply(json.loads(row))
                count += len(rows)
                if len(rows) < 10000:
                    break
                if count % 100000 == 0:
                    print("warm replay", count, bot.last)
            print("warm ready", count, bot.last, bot.status())
            return bot
        finally:
            ROOT = source


def stream(db, paper):
    streams = "/".join(f"{s.lower()}@{kind}" for s in POOL for kind in ("aggTrade", "markPrice@1s"))
    socket = websocket.create_connection("wss://fstream.binance.com/market/stream?streams=" + streams, timeout=10)
    marks, seen, trades, prices = {}, {}, [], {}
    latest = {}
    last_flush = last_log = time.monotonic()
    ready = False
    raw_sequence = db.execute("SELECT COALESCE(MAX(sequence), 0) FROM raw_events").fetchone()[0]
    raw_pending = 0
    try:
        while True:
            item = json.loads(socket.recv())["data"]
            symbol, stamp = item["s"], item["E"]
            raw_sequence += 1
            record_raw(db, raw_sequence, item)
            raw_pending += 1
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
            if stamp >= paper.end + paper.interval:
                catch_up(db, paper, stamp, marks, gap=stamp > paper.end + paper.interval + 10000)
                prices.clear()
            now = time.monotonic()
            if now - last_flush < 0.25 and (paper.settings or not trades):
                continue
            last_flush = now
            if raw_pending:
                db.commit()
                raw_pending = 0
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


def main(argv=None, paper_class=Paper, warm=False):
    import fcntl
    global ROOT, CONFIG
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--state-dir", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    ROOT, CONFIG = args.state_dir, args.config
    ROOT.mkdir(parents=True, exist_ok=True)
    warmed = warm_restore(paper_class) if warm and (ROOT / "initial.json").exists() else None
    with (ROOT / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if warmed else fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect(ROOT / "events.sqlite", timeout=30)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS events(ms INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS raw_events(sequence INTEGER PRIMARY KEY, ms INTEGER NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL, payload TEXT NOT NULL)")
        db.execute("CREATE INDEX IF NOT EXISTS raw_events_ms ON raw_events(ms)")
        db.execute("CREATE TABLE IF NOT EXISTS notifications(ms INTEGER PRIMARY KEY, text TEXT, sent INTEGER)")
        if warmed:
            paper = warmed
            for row, in db.execute("SELECT payload FROM events WHERE ms>? ORDER BY ms", (paper.last,)):
                paper.apply(json.loads(row))
            print("restored", paper.status())
            save("status.json", paper.status())
        else:
            paper = restore(db, paper_class)
        with db:
            enqueue(db, paper.initial["end"], [weekly_message(paper.initial["selection"])], paper.settings.get("name", "激进模拟"))
        while True:
            try:
                stream(db, paper)
            except (websocket.WebSocketException, ConnectionError, TimeoutError) as error:
                print("feed interrupted", error)
                time.sleep(3)


if __name__ == "__main__":
    main()

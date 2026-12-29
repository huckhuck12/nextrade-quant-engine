"""Nautilus Sandbox with recorded windows or the public Binance paper feed."""
import argparse
import asyncio
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from nautilus_trader.adapters.sandbox.config import SandboxExecutionClientConfig
from nautilus_trader.adapters.sandbox.factory import SandboxLiveExecClientFactory as NativeFactory
from nautilus_trader.config import LiveExecEngineConfig, LoggingConfig, TradingNodeConfig
from nautilus_trader.live.node import TradingNode

from app import replay as r
from app import paper
from app.strategy import NexTradeStrategy


class RecordedStrategy(NexTradeStrategy):
    def on_start(self):
        for bar_type in (self.bar_type, self.protection_bar):
            self.msgbus.subscribe(f"data.bars.{bar_type}", self.on_bar)


class SandboxLiveExecClientFactory(NativeFactory):
    # Nautilus 1.221 passes the portfolio by checking the factory class name.
    account = None

    @classmethod
    def create(cls, **kwargs):
        client = NativeFactory.create(**kwargs)
        if cls.account is not None:
            cls.account.register_venue(client.exchange)
        # The 1.221 venue wildcard matches quotes and trades but not bar topics.
        kwargs["msgbus"].subscribe("data.bars.*", client.on_data, priority=1)
        return client


def build(initial, directory):
    config = initial["config"]
    path = directory / "rules.json"
    path.write_text(json.dumps(config))
    rules = r.load_config(path)
    risk = config["risk"]
    exposure = r.PortfolioExposure(risk["gross_exposure_limit"], risk["net_exposure_limit"])
    # Execution checks use a fresh account. Paper's portfolio accounting is a
    # BacktestEngine module and cannot be installed on the stock sandbox venue.
    audit = SimpleNamespace(portfolio_stop=None, payout_pending=None)
    path = directory / "universe.json"
    path.write_text(json.dumps(dict(weeks=[initial["selection"]], allow_empty_weeks=True,
                                    max_symbols=config.get("paper", {}).get("max_symbols", 5))))
    universe = r.WeeklyUniverse(path)
    node = make_node(rules)
    strategies = {}
    for i, symbol in enumerate(initial["bars"], 1):
        instrument = r.make_instrument(initial["specs"][symbol], rules, initial["fees"][symbol])
        node.cache.add_instrument(instrument)
        minutes = config.get("timeframe_minutes", 60)
        bar_type = r.trading_bar_type(instrument, minutes)
        strategy = RecordedStrategy(instrument, bar_type, rules, initial["end"] * 1000000,
                                    f"{i:03}", audit, exposure)
        strategy.protection_bar = r.BarType.from_str(f"{instrument.id}-1-SECOND-LAST-EXTERNAL")
        strategy.weekly_universe = universe
        strategy.paper_fills = []
        node.trader.add_strategy(strategy)
        strategies[symbol] = strategy
    universe.strategies = exposure.strategies = strategies
    node.build()
    return node, strategies


def make_node(rules, account=None):
    venue = SandboxExecutionClientConfig(
        venue="BINANCE", oms_type="HEDGING", account_type="MARGIN", base_currency="USDT",
        starting_balances=[f"{rules.initial_cash} USDT"], default_leverage=Decimal(str(rules.leverage)),
    )
    node = TradingNode(TradingNodeConfig(
        logging=LoggingConfig(log_level="ERROR"),
        exec_engine=LiveExecEngineConfig(reconciliation=False),
        exec_clients={"BINANCE": venue}, timeout_post_stop=0.1,
    ))
    factory = type("SandboxLiveExecClientFactory", (SandboxLiveExecClientFactory,), {"account": account})
    node.add_exec_client_factory("BINANCE", factory)
    return node


def bars(strategies, rows):
    for symbol, values in rows.items():
        strategy = strategies[symbol]
        ins = strategy.instrument
        for row in values:
            stamp = (row[6] + 1) * 1000000
            yield r.Bar(strategy.bar_type, *(ins.make_price(float(x)) for x in row[1:5]),
                        ins.make_qty(float(row[5])), stamp, stamp)


def run(initial, events):
    with TemporaryDirectory() as tmp:
        node, strategies = build(initial, Path(tmp))
        try:
            return node.get_event_loop().run_until_complete(process(node, strategies, initial, events))
        finally:
            node.dispose()


async def process(node, strategies, initial, events):
    try:
        await node.kernel.start_async()
        if not node.trader.is_running:
            raise RuntimeError("Sandbox failed to start")
        for bar in sorted(bars(strategies, initial["bars"]), key=lambda b: b.ts_event):
            node.kernel.data_engine.process(bar)
        await settle(node, None)
        count = 0
        boundary = None
        for event in events:
            boundary = next((key for key in ("selection", "funding", "gap") if event.get(key)), None)
            if boundary:
                break
            count += 1
            if "hours" in event:
                incoming = bars(strategies, event["hours"])
            else:
                incoming = []
                for i, (symbol, value) in enumerate(event["trades"]):
                    strategy = strategies[symbol]
                    ins = strategy.instrument
                    price = ins.make_price(Decimal(value))
                    stamp = event["ms"] * 1000000 + i
                    # Paper stores a price observation, not a traded size. Avoid
                    # treating its placeholder volume as a one-unit liquidity cap.
                    incoming.append(r.Bar(strategy.protection_bar, price, price, price, price,
                                          ins.make_qty(float(ins.max_quantity)), stamp, stamp))
            for bar in incoming:
                strategy = next(st for st in strategies.values() if st.instrument.id == bar.bar_type.instrument_id)
                strategy.startup_entry = bool(event.get("startup"))
                node.kernel.data_engine.process(bar)
                try:
                    await settle(node, strategy)
                except TimeoutError as exc:
                    orders = [(str(order.instrument_id), order.status.name, str(order.quantity))
                              for order in node.cache.orders()]
                    raise RuntimeError(f"event {count} {bar.bar_type}: {orders[-5:]}") from exc
                strategy.startup_entry = False
        for strategy in strategies.values():
            strategy.verify_positions()
            if strategy.rejections:
                raise RuntimeError(str(strategy.rejections))
        return dict(events=count, boundary=boundary, fills={s: st.paper_fills for s, st in strategies.items()})
    finally:
        await node.kernel.stop_async()


async def settle(node, strategy):
    engines = (node.kernel.risk_engine, node.kernel.exec_engine)
    async with asyncio.timeout(5):
        while True:
            await asyncio.sleep(0.001 if strategy and strategy.pending else 0)
            if node.kernel.data_engine.data_qsize() or (strategy and strategy.pending):
                continue
            if all(not (e.cmd_qsize() or e.evt_qsize()) for e in engines):
                return


class StreamingSandbox(paper.Paper):
    strategy_class = RecordedStrategy

    def create_engine(self, rules):
        self.node = make_node(rules, self.account)
        self.loop = self.node.get_event_loop()
        return self.node

    def add_instrument(self, instrument):
        self.node.cache.add_instrument(instrument)

    def add_strategy(self, strategy):
        self.node.trader.add_strategy(strategy)

    def run(self, bars):
        if not self.node.is_built():
            self.node.build()
            self.loop.run_until_complete(self.node.kernel.start_async())
            if not self.node.trader.is_running:
                raise RuntimeError("Sandbox failed to start")
        if bars:
            self.loop.run_until_complete(self.consume(bars))
            self.account.sample_equity()

    async def consume(self, bars):
        if not hasattr(self, "last"):
            for bar in sorted(bars, key=lambda b: b.ts_event):
                self.node.kernel.data_engine.process(bar)
            await settle(self.node, None)
            return
        for bar in sorted(bars, key=lambda b: b.ts_event):
            strategy = self.strategies[self.account.by_id[bar.bar_type.instrument_id]]
            if bar.bar_type == strategy.protection_bar:
                ins = strategy.instrument
                bar = r.Bar(bar.bar_type, bar.open, bar.high, bar.low, bar.close,
                            ins.make_qty(float(ins.max_quantity)), bar.ts_event, bar.ts_init)
            self.account.pre_process(bar)
            self.node.kernel.data_engine.process(bar)
            await settle(self.node, strategy)
        for strategy in self.strategies.values():
            strategy.verify_positions()
            if strategy.rejections:
                raise RuntimeError(str(strategy.rejections))

    def status(self):
        return dict(super().status(), engine="nautilus-sandbox")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--warm", action="store_true")
    parser.add_argument("--config", type=Path, default=paper.CONFIG)
    parser.add_argument("--limit", type=int, default=300)
    args = parser.parse_args(argv)
    if args.stream:
        roots = {Path("/app/data/sandbox-aggressive"), paper.ROOT}
        roots.update(Path(f"/app/data/paper-small-{name}") for name in "abcde")
        if args.state_dir.resolve() not in {root.resolve() for root in roots}:
            parser.error("Unsupported streaming sandbox account directory")
        return paper.main(["--config", str(args.config), "--state-dir", str(args.state_dir)],
                          StreamingSandbox, warm=args.warm)
    if args.limit <= 0:
        parser.error("limit must be positive")
    initial = json.loads((args.state_dir / "initial.json").read_text())
    uri = (args.state_dir / "events.sqlite").resolve().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        events = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM events ORDER BY ms LIMIT ?", (args.limit,))]
    print(json.dumps(run(initial, events)))

from decimal import Decimal
import json
from urllib.request import urlopen

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig, StrategyConfig
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide, PositionSide
from nautilus_trader.model.identifiers import PositionId
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy


class HedgeSmoke(Strategy):
    def __init__(self, instrument, bar_type):
        super().__init__(StrategyConfig(oms_type="HEDGING"))
        self.instrument = instrument
        self.bar_type = bar_type
        self.bar_count = 0
        self.long_id = PositionId("BTC-LONG")
        self.short_id = PositionId("BTC-SHORT")

    def on_start(self):
        self.subscribe_bars(self.bar_type)

    def on_bar(self, bar):
        self.bar_count += 1
        if self.bar_count == 1:
            quantity = self.instrument.make_qty(200 / float(bar.close), round_down=True)
            for side, position_id in ((OrderSide.BUY, self.long_id), (OrderSide.SELL, self.short_id)):
                order = self.order_factory.market(self.instrument.id, side, quantity)
                self.submit_order(order, position_id=position_id)
        if self.bar_count == 2:
            positions = {p.side: p for p in self.cache.positions_open(instrument_id=self.instrument.id)}
            assert positions[PositionSide.LONG].id == self.long_id
            assert positions[PositionSide.SHORT].id == self.short_id
            self.close_position(positions[PositionSide.LONG])
        if self.bar_count == 3:
            positions = self.cache.positions_open(instrument_id=self.instrument.id)
            assert len(positions) == 1 and positions[0].id == self.short_id
            self.close_position(positions[0])


def main():
    endpoint = "https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=6"
    with urlopen(endpoint, timeout=20) as response:
        rows = json.load(response)[:-1]
    instrument = TestInstrumentProvider.btcusdt_perp_binance()
    bar_type = BarType.from_str(f"{instrument.id}-1-HOUR-LAST-EXTERNAL")
    bars = []
    for row in rows:
        prices = [instrument.make_price(float(value)) for value in row[1:5]]
        ts = (row[6] + 1) * 1_000_000
        bars.append(Bar(bar_type, *prices, instrument.make_qty(float(row[5])), ts, ts))
    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR")))
    try:
        engine.add_venue(venue=instrument.id.venue, oms_type=OmsType.HEDGING,
                         account_type=AccountType.MARGIN, base_currency=USDT,
                         starting_balances=[Money(500, USDT)], default_leverage=Decimal(20))
        engine.add_instrument(instrument)
        engine.add_data(bars)
        strategy = HedgeSmoke(instrument, bar_type)
        engine.add_strategy(strategy)
        engine.run()
        assert strategy.bar_count == len(bars)
        assert len(engine.cache.positions_closed()) == 2
        assert not engine.cache.positions_open()
        print(f"HEDGE_OK {instrument.id} bars={len(bars)} positions_closed=2 wallet=500 USDT leverage=20")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()

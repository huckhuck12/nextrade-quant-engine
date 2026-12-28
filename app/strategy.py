from collections import deque
from dataclasses import dataclass


@dataclass
class SideState:
    side: str
    legs: list[tuple[float, float]]

    @property
    def notional(self):
        return sum(price * quantity for price, quantity in self.legs)

    @property
    def average_price(self):
        amount = sum(quantity for _, quantity in self.legs)
        return self.notional / amount if amount else 0.0


class NexTradeLogic:
    def __init__(self, settings):
        self.settings = settings
        self.closes = deque(maxlen=200)
        self.long = SideState('long', [])
        self.short = SideState('short', [])

    @staticmethod
    def ema(values, period):
        if not values:
            return 0.0
        alpha = 2.0 / (period + 1.0)
        result = values[0]
        for value in values[1:]:
            result = alpha * value + (1.0 - alpha) * result
        return result

    def signal(self, close):
        self.closes.append(float(close))
        if len(self.closes) < 60:
            return 0
        values = list(self.closes)
        ema4 = self.ema(values, 4)
        ema10 = self.ema(values, 10)
        ema60 = self.ema(values, 60)
        if ema4 > ema10 and close > ema60:
            return 1
        if ema4 < ema10 and close < ema60:
            return -1
        return 0

    def first_notional(self):
        return float(self.settings['first_margin']) * float(self.settings['leverage'])

    def add_notional(self, state):
        sequence = (2, 4, 8, 16, 32, 64)
        index = min(len(state.legs) - 1, len(sequence) - 1)
        return self.first_notional() * sequence[index]

    def can_add(self, state, price):
        if not state.legs or len(state.legs) >= 7:
            return False
        if state.notional >= float(self.settings['max_notional_per_side']):
            return False
        last_price = state.legs[-1][0]
        spacing = 0.01
        if state.side == 'long':
            return price <= last_price * (1.0 - spacing)
        return price >= last_price * (1.0 + spacing)

from nautilus_trader.trading.strategy import Strategy


class NexTradeStrategy(Strategy):
    """NautilusTrader event adapter for the shared NexTrade logic."""

    def __init__(self, config, settings):
        super().__init__(config)
        self.logic = NexTradeLogic(settings)

    def on_bar(self, bar):
        signal = self.logic.signal(float(bar.close))
        if signal:
            self.log.info(f'NexTrade signal={signal} close={bar.close}')

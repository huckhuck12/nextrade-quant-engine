from core import Leg, Position
from margin import CrossMarginAccount, CrossMarginRules, first_order_notional_from_principal


def test_principal_conversion():
    assert first_order_notional_from_principal(0.3, 50, 10) == 150


def test_cross_margin_account():
    long = Position("long", [Leg("long", 100, 1, "first")])
    short = Position("short", [Leg("short", 100, 0.5, "first")])
    account = CrossMarginAccount(10, CrossMarginRules(maintenance_margin_rate=0.005), long, short)
    assert account.margin_balance(90) == 5
    assert account.maintenance_margin(100) == 0.75
    assert account.liquidation_price(100, "lower") is not None

from shop.cart import Item, average_price, discounted, total
from shop.report import report

CART = [Item("pen", 150, 4), Item("book", 1200)]


def test_total():
    assert total(CART) == 1800


def test_discount():
    assert discounted(CART, 10) == 1620


def test_average_price_is_per_piece():
    assert average_price(CART) == 360


def test_report_of_an_empty_cart():
    assert "Total: 0.00" in report([])

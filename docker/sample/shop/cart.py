"""A cart of items. Prices are whole cents."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Item:
    name: str
    price: int
    count: int = 1


def total(items):
    return sum(item.price * item.count for item in items)


def average_price(items):
    """The average price of one piece."""
    return total(items) / len(items)


def discounted(items, percent):
    """The total after a discount, rounded to whole cents."""
    return total(items) - total(items) * percent // 100

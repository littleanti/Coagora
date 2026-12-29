"""A text report about a cart."""

from shop.cart import average_price, total


def money(cents):
    return f"{cents / 100:.2f}"


def report(items):
    lines = [f"{item.count} x {item.name} at {money(item.price)}" for item in items]
    lines.append(f"Total: {money(total(items))}")
    lines.append(f"Average price: {money(average_price(items))}")
    return "\n".join(lines)

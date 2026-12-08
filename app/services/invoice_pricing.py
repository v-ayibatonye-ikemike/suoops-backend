"""Exact quantity/price resolution shared by invoice entry channels."""

from decimal import Decimal
from typing import Literal


def resolve_unit_price(amount: Decimal, quantity: int, basis: Literal["total", "each"]) -> Decimal:
    if not amount.is_finite() or amount <= 0 or quantity <= 0:
        raise ValueError("Enter a positive price and quantity.")
    price = amount / quantity if basis == "total" else amount
    if price != price.quantize(Decimal("0.01")):
        raise ValueError(
            "That total cannot be split evenly to two decimal places. "
            "Change the total or quantity, or specify the price each."
        )
    return price

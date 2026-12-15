from decimal import Decimal


def invoice_symbol(invoice) -> str:
    return {"USD": "$", "USDT": "USDT "}.get(getattr(invoice, "currency", None), "₦")


def display_value(invoice, value) -> Decimal:
    amount = Decimal(str(value))
    return amount / 100 if getattr(invoice, "currency", None) == "USDT" else amount


def display_total(invoice) -> str:
    return f"{invoice_symbol(invoice)}{display_value(invoice, invoice.amount):,.2f}"

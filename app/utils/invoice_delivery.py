"""
Invoice delivery policy. Settlement details are not online payment instructions.

Single source of truth so the pay page, PDF, WhatsApp templates and billing all
agree — no duplicated logic.
"""

from __future__ import annotations


def online_invoice_fee(gross_kobo: int, *, paid_count: int = 0) -> int:
    """Scale the platform rate and both caps together, rounding half up to kobo."""
    from app.utils.feature_gate import HIGH_VALUE_NAIRA, MIN_PLATFORM_FEE_KOBO

    if gross_kobo <= 0:
        raise ValueError("Invoice amount must be positive")
    if paid_count < 0:
        raise ValueError("Paid count cannot be negative")
    bps = (100, 75, 60, 45, 30, 15, 0)[min(paid_count // 15, 6)]
    cap = bps * (1000 if gross_kobo < HIGH_VALUE_NAIRA * 100 else 2000)
    return max(MIN_PLATFORM_FEE_KOBO, min(cap, (gross_kobo * bps + 5000) // 10000))


def invoice_has_contact(invoice) -> bool:
    """True when the invoice's customer has a phone or email (pay link deliverable)."""
    customer = getattr(invoice, "customer", None)
    return bool(customer and (getattr(customer, "phone", None) or getattr(customer, "email", None)))


def is_online_only(issuer, *, has_contact: bool, channel: str | None = None) -> bool:
    """
    True when an invoice must be paid online (bank account hidden from customer).

    Channel restriction only. Ordinary invoices also have a locked billing
    policy (online_fee_kobo) independent of current merchant settings.
    """
    return channel == "storefront"


def hide_merchant_bank(issuer, channel: str | None = None) -> bool:
    return channel == "storefront" or bool(getattr(issuer, "online_payments_active", False))


def template_bank_params(issuer, *, online_only: bool) -> tuple[str, str, str]:
    """
    (bank_name, account_number, account_name) for WhatsApp invoice templates.

    For online-only invoices the real bank account is replaced with a
    "pay online" instruction so payment flows through the configured gateway.
    Returns non-empty placeholders (Meta rejects empty template params).
    """
    if online_only or hide_merchant_bank(issuer):
        biz = getattr(issuer, "business_name", None) or getattr(issuer, "name", None) or "your order"
        return ("Pay securely online", "Use the link below \U0001f447", biz)
    return (
        getattr(issuer, "bank_name", None) or "N/A",
        getattr(issuer, "account_number", None) or "N/A",
        getattr(issuer, "account_name", None) or "N/A",
    )

"""Who confirmed that a paid invoice was actually paid.

``suoops``: a payment provider verified the money (online invoice, Bitnob
checkout or a charged storefront escrow). Those invoices cannot be marked paid
manually. ``business``: the business recorded the payment itself; SuoOps did
not see the money move. ``under_review``: a recorded payment awaits review.
"""

from __future__ import annotations

from typing import Literal

from sqlalchemy.orm import Session, object_session

from app.models.models import Invoice, StorefrontOrderEscrow

PaymentConfirmation = Literal["suoops", "business", "under_review"]

LABELS: dict[str, str] = {
    "suoops": "Payment confirmed by SuoOps",
    "business": "Payment recorded by the business. SuoOps did not process this payment.",
    "under_review": "Payment recorded by the business and under SuoOps review.",
}


def payment_confirmation(invoice: Invoice, db: Session | None = None) -> PaymentConfirmation | None:
    if getattr(invoice, "status", None) != "paid" or getattr(invoice, "invoice_type", "revenue") != "revenue":
        return None
    if getattr(invoice, "online_fee_kobo", None) is not None or getattr(invoice, "bitnob_checkout_reference", None):
        return "suoops"
    invoice_pk = getattr(invoice, "id", None)
    session = db or (object_session(invoice) if isinstance(invoice, Invoice) else None)
    if session is not None and invoice_pk is not None and session.query(StorefrontOrderEscrow.id).filter(
        StorefrontOrderEscrow.invoice_id == invoice_pk, StorefrontOrderEscrow.charge_reference.isnot(None),
    ).first():
        return "suoops"
    if getattr(invoice, "payment_review_status", None) == "pending":
        return "under_review"
    return "business"

"""Part payments on manual invoices.

A business records money it received against an invoice. The invoice stays
unpaid with a balance due until the payments cover it; the final payment marks
it paid through the normal status path (stock, receipts and payment review).
Only invoices a buyer can pay by bank transfer accept part payments, because an
online checkout would charge the full amount again.
"""

from __future__ import annotations

import hashlib
import logging
import re
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.audit import log_audit_event
from app.models import models

logger = logging.getLogger(__name__)
OPEN_STATUSES = ("pending", "awaiting_confirmation")


def transfer_payable(invoice: models.Invoice, issuer: models.User) -> bool:
    """Whether the buyer can settle this invoice by bank transfer (mirrors confirm-transfer)."""
    from app.services import usd_checkout
    from app.utils.invoice_delivery import hide_merchant_bank, invoice_has_contact, is_online_only

    return not (
        hide_merchant_bank(issuer)
        or invoice.legacy_bank_hidden
        or invoice.online_fee_kobo is not None
        or invoice.bitnob_checkout_reference
        or invoice.currency != "NGN"
        or usd_checkout.eligible(invoice, issuer)
        or is_online_only(issuer, has_contact=invoice_has_contact(invoice), channel=invoice.channel)
    )


def source_fingerprint(text: str, amount: Decimal) -> str:
    """Identify one bank line, ignoring case and spacing, so it cannot be recorded twice."""
    normalized = re.sub(r"\s+", " ", text).strip().upper()
    return hashlib.sha256(f"{amount:.2f}|{normalized}".encode()).hexdigest()


def _locked_invoice(db: Session, issuer_id: int, invoice_id: str) -> models.Invoice:
    invoice = (
        db.query(models.Invoice)
        .filter(models.Invoice.invoice_id == invoice_id, models.Invoice.issuer_id == issuer_id)
        .populate_existing().with_for_update().one_or_none()
    )
    if invoice is None:
        raise LookupError("Invoice not found")
    return invoice


def record_payment(
    db: Session, service, *, issuer_id: int, invoice_id: str, amount: Decimal, recorded_by: int,
    note: str | None = None, source_text: str | None = None,
) -> models.Invoice:
    amount = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    invoice = _locked_invoice(db, issuer_id, invoice_id)
    issuer = db.get(models.User, issuer_id)
    if invoice.invoice_type != "revenue" or invoice.status not in OPEN_STATUSES:
        raise ValueError("Only unpaid sales invoices can take a payment.")
    if not transfer_payable(invoice, issuer):
        raise ValueError("This invoice is paid through online checkout, so part payments aren't available.")
    balance = invoice.balance_due
    if amount <= 0 or amount > balance:
        raise ValueError(f"Enter an amount up to the ₦{balance:,.2f} still due.")
    fingerprint = source_fingerprint(source_text, amount) if source_text and source_text.strip() else None
    if fingerprint:
        existing = db.query(models.InvoicePayment.invoice_id).filter_by(
            issuer_id=issuer_id, source_hash=fingerprint,
        ).first()
        if existing:
            raise ValueError("This bank transfer is already recorded.")
    db.add(models.InvoicePayment(
        invoice_id=invoice.id, issuer_id=issuer_id, amount=amount, note=(note or "").strip()[:200] or None,
        source_hash=fingerprint, recorded_by_user_id=recorded_by,
    ))
    invoice.amount_paid = Decimal(invoice.amount_paid or 0) + amount
    try:
        if amount == balance:
            db.flush()
            invoice = service.update_status(issuer_id, invoice_id, "paid", updated_by_user_id=recorded_by)
        else:
            db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError("This bank transfer is already recorded.") from exc
    except Exception:
        db.rollback()
        raise
    if getattr(service, "cache", None):
        service.cache.invalidate_invoice(invoice_id)
        service.cache.invalidate_user_invoices(issuer_id)
    log_audit_event(
        "invoice.payment_recorded", user_id=recorded_by, invoice_id=invoice_id,
        amount=str(amount), completed=invoice.status == "paid", matched=fingerprint is not None,
    )
    return invoice


def remove_payment(db: Session, *, issuer_id: int, invoice_id: str, payment_id: int, removed_by: int) -> models.Invoice:
    invoice = _locked_invoice(db, issuer_id, invoice_id)
    if invoice.status not in OPEN_STATUSES:
        raise ValueError("Payments on a paid or cancelled invoice can't be removed.")
    payment = db.query(models.InvoicePayment).filter_by(id=payment_id, invoice_id=invoice.id).one_or_none()
    if payment is None:
        raise LookupError("Payment not found")
    invoice.amount_paid = max(Decimal(invoice.amount_paid or 0) - payment.amount, Decimal("0"))
    db.delete(payment)
    db.commit()
    log_audit_event("invoice.payment_removed", user_id=removed_by, invoice_id=invoice_id, amount=str(payment.amount))
    return invoice


def list_payments(db: Session, invoice: models.Invoice) -> list[dict]:
    rows = db.query(models.InvoicePayment).filter_by(invoice_id=invoice.id).order_by(models.InvoicePayment.id)
    return [
        {"id": row.id, "amount": str(row.amount), "note": row.note, "matched": row.source_hash is not None,
         "created_at": row.created_at.isoformat()}
        for row in rows
    ]

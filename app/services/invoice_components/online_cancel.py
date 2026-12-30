"""Merchant cancel of online invoices whose checkout was opened but never paid.

A customer who opens the pay link and abandons the hosted checkout leaves a PENDING
PaymentTransaction behind. Cancelling is self-serve once the provider confirms the
attempt was not paid; anything paid, processing or unverifiable stays blocked.
Provider identifiers are retained so a late payment still reaches the existing
late-payment review path in the webhook handlers.
"""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import models

logger = logging.getLogger(__name__)

# A checkout younger than this may still be completing (e.g. a bank transfer in flight).
CHECKOUT_SETTLE_WINDOW = dt.timedelta(minutes=30)

PAYMENT_DETECTED = "payment_detected"
HELD_FOR_REVIEW = "held_for_review"
CHECKOUT_IN_PROGRESS = "checkout_in_progress"
CRYPTO_CHECKOUT = "crypto_checkout"
UNVERIFIED = "unverified"

_UNPAID, _PAID, _PENDING, _UNKNOWN = "unpaid", "paid", "pending", "unknown"


def block_message(reason: str, invoice_id: str) -> str:
    messages = {
        PAYMENT_DETECTED: "A payment was detected on this invoice. It needs a refund, not a cancel. "
        f"Contact support with invoice ID {invoice_id}.",
        HELD_FOR_REVIEW: f"A payment on this invoice is held for review. Contact support with invoice ID {invoice_id}.",
        CHECKOUT_IN_PROGRESS: "The customer has a payment in progress. "
        f"Try again in 30 minutes or contact support with invoice ID {invoice_id}.",
        CRYPTO_CHECKOUT: f"A crypto checkout is open on this invoice. Contact support with invoice ID {invoice_id}.",
        UNVERIFIED: "We couldn't confirm the customer's payment status right now. "
        f"Try again in a few minutes or contact support with invoice ID {invoice_id}.",
    }
    return messages[reason]


def _attempts(db: Session, invoice: models.Invoice, *, lock: bool = False) -> list:
    from app.models.payment_models import PaymentTransaction

    query = db.query(PaymentTransaction).filter(
        PaymentTransaction.user_id == invoice.issuer_id,
        PaymentTransaction.payment_metadata["invoice_id"].as_string() == invoice.invoice_id,
    )
    if lock:
        query = query.order_by(PaymentTransaction.id).populate_existing().with_for_update(nowait=True)
    return query.all()


def _escrow(db: Session, invoice: models.Invoice, *, lock: bool = False):
    query = db.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id)
    if lock:
        query = query.populate_existing().with_for_update(nowait=True)
    return query.one_or_none()


def _recent(txn, now: dt.datetime) -> bool:
    created = txn.created_at
    if created is None:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    return now - created < CHECKOUT_SETTLE_WINDOW


def _open_attempt(txn) -> bool:
    from app.models.payment_models import PaymentStatus

    return txn.status == PaymentStatus.PENDING


def _block_reason(invoice: models.Invoice, escrow, attempts: list, now: dt.datetime) -> str | None:
    from app.models.payment_models import PaymentStatus

    if escrow is not None and escrow.held_for_review:
        return HELD_FOR_REVIEW
    if invoice.paid_at or (escrow is not None and escrow.status not in {"pending", "canceled"}):
        return PAYMENT_DETECTED
    for txn in attempts:
        meta = txn.payment_metadata or {}
        if (
            txn.paid_at or txn.status not in {PaymentStatus.PENDING, PaymentStatus.FAILED, PaymentStatus.CANCELLED}
            or (_open_attempt(txn) and meta.get("provider_transaction_id"))
        ):
            return PAYMENT_DETECTED
    if escrow is not None and escrow.charge_reference and escrow.charge_reference not in {
        txn.reference for txn in attempts
    }:
        return PAYMENT_DETECTED
    if invoice.bitnob_checkout_reference:
        return CRYPTO_CHECKOUT
    if any(_open_attempt(txn) and _recent(txn, now) for txn in attempts):
        return CHECKOUT_IN_PROGRESS
    return None


def cancel_block_reason(db: Session, invoice: models.Invoice) -> str | None:
    """Cheap (no provider call) reason the merchant can't cancel right now.

    ``None`` means cancel is allowed or not applicable. Open checkouts older than the
    settle window are reported as ``None``: cancelling verifies them with the provider.
    """
    if invoice.online_fee_kobo is None or invoice.status != "pending":
        return None
    return _block_reason(invoice, _escrow(db, invoice), _attempts(db, invoice), dt.datetime.now(dt.timezone.utc))


def _not_found(raw: dict | None) -> bool:
    message = str((raw or {}).get("message") or "").lower()
    return "not found" in message or "no transaction was found" in message


def _provider_verdict(txn) -> str:
    from app.services.collections import get_collection_provider_named

    collector = (txn.payment_metadata or {}).get("collector") or "paystack"
    if collector not in {"paystack", "flutterwave"}:
        return _UNKNOWN
    try:
        result = get_collection_provider_named(collector).verify_charge(txn.reference)
    except Exception:  # noqa: BLE001 — any provider failure fails closed
        logger.exception("Checkout verify failed before cancel (ref=%s)", txn.reference)
        return _UNKNOWN
    if result.status == "successful":
        return _PAID
    if result.status == "pending":
        return _PENDING
    if result.status == "failed" or (result.status == "unknown" and _not_found(result.raw)):
        return _UNPAID
    return _UNKNOWN


def verify_open_checkouts(db: Session, issuer_id: int, invoice_id: str) -> dict[str, str]:
    """Ask each provider about open checkout attempts. Runs without row locks so a
    slow provider never holds the invoice lock; the locked pass re-checks everything."""
    invoice = db.query(models.Invoice).filter_by(invoice_id=invoice_id, issuer_id=issuer_id).one_or_none()
    if invoice is None or invoice.online_fee_kobo is None or invoice.status != "pending":
        return {}
    attempts = _attempts(db, invoice)
    if _block_reason(invoice, _escrow(db, invoice), attempts, dt.datetime.now(dt.timezone.utc)):
        return {}
    return {txn.reference: _provider_verdict(txn) for txn in attempts if _open_attempt(txn)}


def ensure_cancellable(db: Session, invoice: models.Invoice, verdicts: dict[str, str]):
    """Caller holds the invoice lock. Raises a specific ValueError unless every open
    attempt was confirmed unpaid. Returns ``(escrow, open_attempts)`` to close."""
    # Webhooks lock the payment row before the invoice; we hold the invoice lock, so
    # never wait on those rows (deadlock). A busy row means a payment is being processed.
    try:
        with db.begin_nested():
            escrow = _escrow(db, invoice, lock=True)
            attempts = _attempts(db, invoice, lock=True)
    except OperationalError as exc:
        logger.info("Checkout rows busy during cancel of %s: %s", invoice.invoice_id, exc)
        raise ValueError(block_message(CHECKOUT_IN_PROGRESS, invoice.invoice_id)) from exc
    if reason := _block_reason(invoice, escrow, attempts, dt.datetime.now(dt.timezone.utc)):
        raise ValueError(block_message(reason, invoice.invoice_id))
    open_attempts = [txn for txn in attempts if _open_attempt(txn)]
    for txn in open_attempts:
        verdict = verdicts.get(txn.reference)
        if verdict == _PAID:
            raise ValueError(block_message(PAYMENT_DETECTED, invoice.invoice_id))
        if verdict == _PENDING:
            raise ValueError(block_message(CHECKOUT_IN_PROGRESS, invoice.invoice_id))
        if verdict != _UNPAID:
            raise ValueError(block_message(UNVERIFIED, invoice.invoice_id))
    return escrow, open_attempts


def close_abandoned_checkouts(escrow, open_attempts: list) -> None:
    """Mark provider-confirmed unpaid attempts failed, keeping every provider identifier."""
    from app.models.payment_models import PaymentStatus

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    for txn in open_attempts:
        txn.status = PaymentStatus.FAILED
        txn.failure_reason = "Checkout not paid; closed when the merchant cancelled the invoice."
        txn.payment_metadata = {**(txn.payment_metadata or {}), "closed_on_cancel_at": now}
    # A USD reservation (charge_reference) is closed by the USD checkout guard instead.
    if escrow is not None and not escrow.charge_reference:
        escrow.status = "canceled"

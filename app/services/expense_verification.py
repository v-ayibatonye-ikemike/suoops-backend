"""Expense review rules. An uploaded document alone never proves payment."""

import hashlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.inventory_models import PurchaseOrder, Supplier
from app.models.models import Invoice, User
from app.models.payment_models import PaymentProvider, PaymentStatus, PaymentTransaction
from app.models.team_models import Team, TeamMember

REVIEW_THRESHOLD = Decimal("500000")
CONFIRMED = {"supplier_confirmed", "payment_verified"}
REASONS = {
    "large_expense": "Expenses from ₦500,000 need payment evidence.",
    "expense_outlier": "This expense is unusually high compared with recorded sales.",
    "possible_split": "Expenses for this supplier on the same day reach ₦500,000.",
    "evidence_mismatch": "The document did not match the expense. Check the amount, date, supplier and reference.",
    "duplicate_evidence": "This document or reference has already been used.",
    "supplier_declined": "The supplier declined this expense. Check the details before trying again.",
    "delivery_failed": "The confirmation email could not be sent. Check the address and retry.",
}


def needs_expense_review():
    return (Invoice.invoice_type == "expense") & (
        (Invoice.status == "expense_draft")
        | (
            (Invoice.status == "paid")
            & (Invoice.amount >= REVIEW_THRESHOLD)
            & func.coalesce(Invoice.expense_verification_status, "").notin_(CONFIRMED)
        )
    )


def apply_review_policy(db: Session, invoice: Invoice) -> None:
    """Serialize per business so simultaneous purchases cannot miss each other."""
    db.query(User.id).filter(User.id == invoice.issuer_id).with_for_update().one()
    amount = invoice.amount.quantize(Decimal("0.01"))
    reason = None
    if amount >= REVIEW_THRESHOLD:
        sales = db.query(func.sum(Invoice.amount)).filter(
            Invoice.issuer_id == invoice.issuer_id, Invoice.invoice_type == "revenue", Invoice.status == "paid",
            Invoice.currency == "NGN",
        ).scalar() or Decimal(0)
        reason = "expense_outlier" if amount > sales * 10 else "large_expense"
    elif (invoice.merchant or invoice.vendor_name or "").strip():
        supplier = (invoice.merchant or invoice.vendor_name or "").strip().lower()
        day = (invoice.due_date or invoice.created_at).date()
        others = db.query(func.sum(Invoice.amount)).filter(
            Invoice.issuer_id == invoice.issuer_id, Invoice.invoice_type == "expense",
            Invoice.id != invoice.id, Invoice.status.in_(("paid", "expense_draft")),
            func.date(func.coalesce(Invoice.due_date, Invoice.created_at)) == day,
            func.lower(func.trim(func.coalesce(Invoice.merchant, Invoice.vendor_name, ""))) == supplier,
        ).scalar() or Decimal(0)
        if amount + others >= REVIEW_THRESHOLD:
            reason = "possible_split"

    if reason or invoice.status == "expense_draft":
        invoice.status = "expense_draft"
        invoice.paid_at = None
        invoice.verified = False
        invoice.expense_verification_status = "draft"
        if not (invoice.expense_flag_reason or "").startswith("possible_duplicate:"):
            invoice.expense_flag_reason = reason or invoice.expense_flag_reason
        invoice.expense_confirmation_digest = None
        invoice.expense_confirmation_expires = None
        invoice.expense_supplier_email = None


def review_details(invoice: Invoice) -> tuple[str | None, str | None]:
    status = invoice.expense_verification_status
    if status in CONFIRMED:
        return status, None
    if invoice.status != "expense_draft":
        if invoice.amount >= REVIEW_THRESHOLD:
            return "flagged", "Historical expense of ₦500,000 or more. Review the supporting records."
        return None, None
    if status == "evidence_submitted":
        expiry = invoice.expense_confirmation_expires
        if expiry and expiry.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc):
            return status, "Waiting for the supplier to confirm by email."
        return "draft", "The confirmation link expired. Submit evidence again."
    reason = invoice.expense_flag_reason or ""
    if reason.startswith("possible_duplicate:"):
        return "flagged", "Possible duplicate. Check whether this expense was already recorded."
    return status, REASONS.get(reason, "Provide evidence to confirm this expense.")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def normalized(value: str) -> str:
    return "".join(char for char in value.casefold() if char.isalnum())


def is_internal_email(db: Session, owner_id: int, email: str) -> bool:
    def mailbox(address: str) -> str:
        local, _, domain = address.strip().casefold().partition("@")
        if domain in {"gmail.com", "googlemail.com"}:
            local, domain = local.replace(".", ""), "gmail.com"
        return local.split("+")[0] + "@" + domain

    members = db.query(TeamMember.user_id).join(Team, Team.id == TeamMember.team_id).filter(
        Team.admin_user_id == owner_id
    )
    emails = db.query(User.email).filter((User.id == owner_id) | User.id.in_(members))
    return any(address and mailbox(address) == mailbox(email) for (address,) in emails)


def document_matches(invoice: Invoice, data: dict, reference: str, email: str) -> bool:
    try:
        amount = Decimal(str(data.get("amount")))
    except InvalidOperation:
        return False
    if not amount.is_finite() or amount != invoice.amount:
        return False
    merchant = data.get("business_name")
    text = data.get("raw_text")
    if not isinstance(merchant, str) or not isinstance(text, str):
        return False
    references = re.findall(r"[A-Za-z0-9][A-Za-z0-9._/-]*", text)
    if not any(normalized(word) == normalized(reference) for word in references):
        return False
    if not reference.startswith("INVPAY-") and email not in re.findall(
        r"[\w.+-]+@[\w.-]+\.\w+", text.casefold()
    ):
        return False
    return (
        invoice.currency == "NGN"
        and data.get("currency") in ("NGN", "Naira", "₦")
        and data.get("confidence") in ("high", "medium")
        and data.get("date") == (invoice.due_date or invoice.created_at).date().isoformat()
        and normalized(merchant) == normalized(invoice.merchant or invoice.vendor_name or "")
    )


def matches_purchase_supplier(db: Session, invoice: Invoice, email: str) -> bool:
    supplier = db.query(Supplier).join(PurchaseOrder, PurchaseOrder.supplier_id == Supplier.id).filter(
        PurchaseOrder.user_id == invoice.issuer_id, PurchaseOrder.expense_invoice_id == invoice.id,
        Supplier.user_id == invoice.issuer_id,
    ).one_or_none()
    if not supplier:
        return True
    return (
        normalized(supplier.name) == normalized(invoice.merchant or invoice.vendor_name or "")
        and (not supplier.email or supplier.email.strip().casefold() == email)
    )


def matches_invoice_payment(db: Session, invoice: Invoice, reference: str, email: str) -> bool:
    """Corroborate checkout details. Seller-entered contact data is not payer identity."""
    transaction = db.query(PaymentTransaction).filter_by(reference=reference).with_for_update().one_or_none()
    if not transaction or not transaction.paid_at or not invoice.issuer.email:
        return False
    meta = transaction.payment_metadata or {}
    if (
        transaction.status != PaymentStatus.SUCCESS
        or transaction.provider not in {PaymentProvider.PAYSTACK, PaymentProvider.FLUTTERWAVE}
        or transaction.user_id == invoice.issuer_id
        or transaction.currency != "NGN"
        or transaction.amount != invoice.amount * 100
        or not transaction.customer_email
        or transaction.customer_email.casefold() != invoice.issuer.email.casefold()
        or meta.get("payment_type") != "invoice_payment"
        or not meta.get("invoice_id")
    ):
        return False
    paid = transaction.paid_at
    if not paid.tzinfo:
        paid = paid.replace(tzinfo=timezone.utc)
    if paid.astimezone(timezone(timedelta(hours=1))).date() != (invoice.due_date or invoice.created_at).date():
        return False
    sale = db.query(Invoice).filter_by(
        invoice_id=meta["invoice_id"], issuer_id=transaction.user_id, invoice_type="revenue",
        currency="NGN", status="paid",
    ).one_or_none()
    return bool(
        sale and sale.paid_at and sale.payment_review_status not in ("pending", "rejected")
        and sale.issuer.email and sale.issuer.email.casefold() == email
        and normalized(sale.issuer.business_name or sale.issuer.name) == normalized(invoice.merchant or "")
    )


def finish_review(invoice: Invoice, status: str) -> None:
    if status not in CONFIRMED or invoice.status != "expense_draft":
        raise ValueError("Only verified drafts can be submitted")
    invoice.expense_verification_status = status
    invoice.expense_confirmation_digest = None
    invoice.expense_confirmation_expires = None
    if not (invoice.expense_flag_reason or "").startswith("possible_duplicate:"):
        invoice.expense_flag_reason = None
    invoice.verified = status == "payment_verified"
    invoice.status = "paid"
    invoice.paid_at = invoice.due_date or invoice.created_at
    invoice.status_updated_at = datetime.now(timezone.utc)

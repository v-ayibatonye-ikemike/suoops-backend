"""Merchant evidence intake and single-use, email-addressed supplier decisions."""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import EmailStr
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.dependencies import get_data_owner_id
from app.api.rate_limit import limiter
from app.core.audit import log_audit_event
from app.core.config import settings
from app.db.session import get_db
from app.models.expense_schemas import ExpenseOut
from app.models.models import Invoice
from app.services import expense_verification as review
from app.services.expense_service import expense_invoice_to_out
from app.services.ocr_service import OCRService, check_ocr_quota, record_ocr_use
from app.storage.s3_client import s3_client
from app.utils.file_validation import validate_file_magic_bytes
from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

router = APIRouter(tags=["expense-verification"])
logger = logging.getLogger(__name__)
DbDep = Annotated[Session, Depends(get_db)]
OwnerDep = Annotated[int, Depends(get_data_owner_id)]


def _draft(db: Session, owner: int, expense_id: int, *, lock: bool = False) -> Invoice:
    query = db.query(Invoice).filter_by(id=expense_id, issuer_id=owner, invoice_type="expense")
    if lock:
        query = query.populate_existing().with_for_update()
    invoice = query.one_or_none()
    if not invoice:
        raise HTTPException(404, "Expense not found.")
    if invoice.status != "expense_draft":
        raise HTTPException(409, "This expense is not awaiting evidence.")
    return invoice


def _flag(db: Session, invoice: Invoice, reason: str) -> dict:
    invoice.status_updated_at = datetime.now(timezone.utc)
    invoice.expense_verification_status = "flagged"
    invoice.expense_flag_reason = reason
    invoice.expense_confirmation_digest = None
    invoice.expense_confirmation_expires = None
    db.commit()
    return expense_invoice_to_out(invoice)


@router.post("/expenses/{expense_id}/evidence", response_model=ExpenseOut)
@limiter.limit("5/minute")
async def submit_evidence(
    request: Request,
    expense_id: int,
    data_owner_id: OwnerDep,
    db: DbDep,
    file: UploadFile,
    reference: Annotated[str, Form(min_length=4, max_length=100, pattern=r"^[A-Za-z0-9._/-]+$")],
    supplier_email: Annotated[EmailStr, Form(max_length=255)],
):
    invoice = _draft(db, data_owner_id, expense_id)
    merchant = (invoice.merchant or invoice.vendor_name or "").strip()
    description = invoice.lines[0].description.strip() if invoice.lines else ""
    if not review.normalized(merchant) or not description or description == invoice.category or not invoice.category:
        raise HTTPException(422, "Add a supplier, category and description first.")
    if (invoice.due_date or invoice.created_at).date() > datetime.now(timezone(timedelta(hours=1))).date():
        raise HTTPException(422, "Choose a payment date that is not in the future.")
    email = str(supplier_email).casefold()
    if review.is_internal_email(db, data_owner_id, email):
        raise HTTPException(422, "Use the supplier’s email, not an address on your team.")
    if not review.matches_purchase_supplier(db, invoice, email):
        raise HTTPException(422, "Use the supplier name and email on the linked purchase order.")
    reference = reference.upper()
    key = review.normalized(reference)
    if len(key) < 4:
        raise HTTPException(422, "Enter a valid payment reference.")
    if key.startswith("invpay") and not reference.startswith("INVPAY-"):
        raise HTTPException(422, "Enter the complete SuoOps payment reference.")
    content_type = file.content_type
    if content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(415, "Upload a JPEG, PNG or WebP receipt.")
    image = await file.read(10 * 1024 * 1024 + 1)
    if len(image) > 10 * 1024 * 1024:
        raise HTTPException(413, "The receipt must be at most 10 MB.")
    if not validate_file_magic_bytes(image, content_type):
        raise HTTPException(422, "Invalid receipt image.")
    fingerprint = hashlib.sha256(image).hexdigest()
    ref_digest = review.digest(key)
    version = invoice.status_updated_at
    db.rollback()
    if not check_ocr_quota(data_owner_id):
        raise HTTPException(429, "Monthly receipt scan limit reached.")
    record_ocr_use(data_owner_id)
    scan = await OCRService().parse_receipt(
        image, context="Expense evidence. Extract the supplier or beneficiary as business_name. "
        "Include the printed transaction reference and supplier email in raw_text. Do not infer missing details.",
    )
    if not scan.get("success"):
        raise HTTPException(422, "Could not read the receipt. Try a clearer image or retry later.")
    invoice = _draft(db, data_owner_id, expense_id)
    if invoice.status_updated_at != version:
        raise HTTPException(409, "The expense changed. Refresh it before resubmitting.")
    duplicate = db.query(Invoice.id).filter(
        Invoice.id != invoice.id, or_(
            Invoice.expense_reference_digest == ref_digest,
            Invoice.expense_evidence_digest == fingerprint,
        ),
    ).first()
    matches = review.document_matches(invoice, scan, reference, email)
    db.rollback()
    receipt_url = None
    if matches and not duplicate:
        receipt_url = await s3_client.upload_file(
            image, f"receipts/expenses/{data_owner_id}/{expense_id}/{fingerprint}", content_type=content_type,
        )
    invoice = _draft(db, data_owner_id, expense_id, lock=True)
    if invoice.status_updated_at != version:
        raise HTTPException(409, "The expense changed. Refresh it before resubmitting.")
    if duplicate:
        return _flag(db, invoice, "duplicate_evidence")
    if not matches:
        return _flag(db, invoice, "evidence_mismatch")
    if not receipt_url:
        raise HTTPException(503, "Could not store the receipt. Please retry.")
    payment = reference.startswith("INVPAY-")
    if payment and not review.matches_invoice_payment(db, invoice, reference, email):
        return _flag(db, invoice, "evidence_mismatch")

    invoice.expense_evidence_digest = fingerprint
    invoice.expense_reference_digest = ref_digest
    invoice.expense_supplier_email = email
    invoice.status_updated_at = datetime.now(timezone.utc)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Evidence is already in use. Check your expenses.") from exc
    invoice.receipt_url = receipt_url
    token = secrets.token_urlsafe(32)
    invoice.expense_verification_status = "evidence_submitted"
    invoice.expense_confirmation_digest = review.digest(token)
    invoice.expense_confirmation_expires = datetime.now(timezone.utc) + timedelta(hours=48)
    link = f"{settings.BACKEND_URL.rstrip('/')}/public/expense-confirmations/#{token}"
    body = (
        f"A customer reported paying your business ₦{invoice.amount:,.2f} "
        f"on {(invoice.due_date or invoice.created_at).date()} (reference ending {reference[-4:]}).\n"
        f"Check your own records, then confirm or decline within 48 hours: {link}\n"
        "Do not forward this private link. SuoOps will never ask you for a password or payment here."
    )
    db.commit()
    try:
        sent = await run_in_threadpool(send_smtp_email, email, "Confirm a supplier payment on SuoOps", None, body)
    except EmailOutcomeUnknown:
        logger.warning("Supplier email delivery uncertain for expense %s", expense_id)
        sent = False
    if not sent:
        invoice = _draft(db, data_owner_id, expense_id, lock=True)
        if invoice.expense_confirmation_digest == review.digest(token):
            return _flag(db, invoice, "delivery_failed")
    log_audit_event("expense.evidence_submitted", user_id=data_owner_id, expense_id=expense_id)
    return expense_invoice_to_out(invoice)


def _request(db: Session, token: str) -> Invoice:
    query = db.query(Invoice).filter_by(
        invoice_type="expense", status="expense_draft", expense_verification_status="evidence_submitted",
        expense_confirmation_digest=review.digest(token),
    ).filter(Invoice.expense_confirmation_expires > datetime.now(timezone.utc))
    invoice = query.with_for_update().one_or_none()
    if not invoice:
        raise HTTPException(410, "This confirmation link has expired or was already used.")
    return invoice


def _page(content: str) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width, initial-scale=1"><title>SuoOps | Supplier confirmation</title>'
        '<style>body{font:17px/1.5 system-ui;max-width:32rem;margin:8vh auto;padding:1rem;color:#153d35}'
        'button{font:inherit;margin:8px;padding:12px;border:1px solid;border-radius:8px;background:white}'
        'button:first-child{background:#064e3b;color:white}</style><main><h1>SuoOps</h1>'
        + content.replace("NONCE", nonce) + "</main></html>",
        headers={
            "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                "form-action 'self'; frame-ancestors 'none'"
            ),
        },
    )


@router.get("/public/expense-confirmations/", response_class=HTMLResponse)
@limiter.limit("30/minute")
def view_supplier_request(request: Request):
    # Keep the token out of access logs and GET requests from email scanners.
    return _page(
        "<h2>Did you receive the payment described in the email?</h2>"
        "<p>Only confirm if you represent this supplier and have matched the payment to your records.</p>"
        '<p id="missing">Open the original email link with JavaScript enabled.</p>'
        '<form method="post" hidden><button name="decision" value="confirm">Confirm receipt</button>'
        '<input type="hidden" name="token">'
        '<button name="decision" value="decline">Decline</button></form>'
        '<script nonce="NONCE">const token=location.hash.slice(1);'
        'if(/^[A-Za-z0-9_-]{43}$/.test(token)){document.forms[0].elements.token.value=token;'
        'document.forms[0].hidden=false;document.getElementById("missing").hidden=true;'
        'history.replaceState(null,"",location.pathname)}</script>'
    )


@router.post("/public/expense-confirmations/", response_class=HTMLResponse)
@limiter.limit("10/minute")
def decide_supplier_request(
    request: Request, token: Annotated[str, Form(min_length=43, max_length=43)],
    db: DbDep, decision: Annotated[Literal["confirm", "decline"], Form()],
):
    invoice = _request(db, token)
    if decision == "confirm":
        email = invoice.expense_supplier_email
        if not email or review.is_internal_email(db, invoice.issuer_id, email):
            raise HTTPException(409, "A business cannot confirm its own expense.")
        if not review.matches_purchase_supplier(db, invoice, email):
            raise HTTPException(409, "The purchase supplier has changed. Ask the customer to resubmit.")
        review.finish_review(invoice, "supplier_confirmed")
        db.commit()
    else:
        _flag(db, invoice, "supplier_declined")
    log_audit_event("expense.supplier_decision", user_id=invoice.issuer_id, expense_id=invoice.id, decision=decision)
    return _page("<h2>Response recorded</h2><p>Thank you. You can close this page.</p>")

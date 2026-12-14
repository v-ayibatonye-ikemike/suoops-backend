"""One corporate transfer, never a merchant payout or an automatic retry."""

import datetime as dt
import re

import httpx
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.audit import log_audit_event
from app.core.config import settings
from app.db.base_class import Base
from app.services.payouts import paystack
from app.services.payouts.base import PayoutError

REFERENCE = "suoops-corporate-uba-probe-v1"
AMOUNT = 10_000
FEE = 1_000
BANK = "033"
COMPANY = "SUOOPS LTD"


class Probe(Base):
    __tablename__ = "corporate_payout_probe"
    reference = sa.Column(sa.String(64), primary_key=True)
    admin_id = sa.Column(sa.Integer, nullable=False)
    recipient = sa.Column(sa.String(128), nullable=False)
    status = sa.Column(sa.String(24), nullable=False)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    checked_at = sa.Column(sa.DateTime(timezone=True))


def configured() -> bool:
    return (
        settings.ENV == "prod"
        and (settings.PAYSTACK_SECRET or "").startswith("sk_live_")
        and bool(re.fullmatch(r"[0-9]{6}8294", settings.PAYSTACK_TEST_UBA_ACCOUNT))
    )


def _request(path: str, *, params: dict | None = None, body: dict | None = None):
    try:
        with paystack.paystack_client(timeout=15) as client:
            url = paystack._PAYSTACK_BASE + path
            if body is None:
                response = client.get(url, headers=paystack._headers(), params=params)
            else:
                response = client.post(url, headers=paystack._headers(), json=body)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError, PayoutError) as exc:
        raise HTTPException(502, "Paystack check unavailable. No new transfer permitted.") from exc
    if not isinstance(payload, dict) or payload.get("status") is not True:
        raise HTTPException(502, "Paystack could not confirm the request.")
    return payload.get("data")


def balance() -> int:
    rows = _request("/balance")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("currency") == "NGN" and type(row.get("balance")) is int:
                return row["balance"]
    raise HTTPException(502, "NGN balance unavailable.")


def preflight(db: Session) -> None:
    if not configured():
        raise HTTPException(403, "Live payout test disabled.")
    if db.get(Probe, REFERENCE):
        raise HTTPException(409, "Test already reserved. Check its status instead.")
    if balance() < AMOUNT + FEE:
        raise HTTPException(409, "Insufficient available balance including transfer fee.")


def _recipient() -> str:
    account = settings.PAYSTACK_TEST_UBA_ACCOUNT
    bank = {"bank_code": BANK, "account_number": account}
    resolved = _request("/bank/resolve", params=bank)
    if (
        not isinstance(resolved, dict)
        or resolved.get("account_number") != account
        or " ".join(str(resolved.get("account_name")).upper().split()) != COMPANY
    ):
        raise HTTPException(409, "UBA could not verify the SUOOPS LTD account.")
    data = _request("/transferrecipient", body={**bank, "type": "nuban", "currency": "NGN", "name": COMPANY})
    details = data.get("details") if isinstance(data, dict) else None
    if (
        not isinstance(details, dict)
        or any(details.get(key) != value for key, value in bank.items())
        or data.get("domain") != "live"
        or data.get("currency") != "NGN"
        or data.get("active") is not True
        or not re.fullmatch(r"RCP_[A-Za-z0-9]+", str(data.get("recipient_code")))
    ):
        raise HTTPException(409, "Recipient does not match the verified company destination.")
    return data["recipient_code"]


def snapshot(db: Session) -> dict:
    row = db.get(Probe, REFERENCE)
    enabled = configured()
    return {
        "enabled": enabled,
        "balance_kobo": balance() if enabled and not row else None,
        "amount_kobo": AMOUNT,
        "fee_kobo": FEE,
        "status": row.status if row else "unused",
        "reference": REFERENCE if row else None,
        "created_at": row.created_at if row else None,
        "checked_at": row.checked_at if row else None,
    }


def submit(db: Session, admin_id: int) -> dict:
    preflight(db)
    recipient = _recipient()
    db.add(Probe(reference=REFERENCE, admin_id=admin_id, recipient=recipient, status="unconfirmed"))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Test already reserved. Check status only.") from exc
    log_audit_event("admin.payout_probe.reserved", user_id=admin_id, reference=REFERENCE, amount_kobo=AMOUNT)
    try:
        result = paystack.PaystackPayoutProvider().transfer_to_recipient(
            recipient=recipient, amount_kobo=AMOUNT, reference=REFERENCE, reason="SuoOps corporate payout test"
        )
    except (PayoutError, ValueError, AttributeError) as exc:
        log_audit_event("admin.payout_probe.unknown", user_id=admin_id, reference=REFERENCE)
        raise HTTPException(502, "Submission uncertain. Check status only. Do not repeat.") from exc
    log_audit_event("admin.payout_probe.response", user_id=admin_id, reference=REFERENCE, status=result.status)
    return reconcile(db, admin_id)


def reconcile(db: Session, admin_id: int) -> dict:
    row = db.get(Probe, REFERENCE)
    if not row:
        raise HTTPException(404, "No payout test to verify.")
    if settings.ENV != "prod" or not (settings.PAYSTACK_SECRET or "").startswith("sk_live_"):
        raise HTTPException(403, "Live verification unavailable.")
    data = _request(f"/transfer/verify/{REFERENCE}")
    recipient = data.get("recipient") if isinstance(data, dict) else None
    if (
        not isinstance(recipient, dict)
        or recipient.get("recipient_code") != row.recipient
        or data.get("reference") != REFERENCE
        or data.get("domain") != "live"
        or data.get("currency") != "NGN"
        or data.get("source") != "balance"
        or data.get("amount") != AMOUNT
        or data.get("status") not in ("pending", "success", "failed", "reversed", "otp", "received", "processing")
    ):
        log_audit_event("admin.payout_probe.mismatch", user_id=admin_id, reference=REFERENCE)
        raise HTTPException(502, "Transfer evidence incomplete or mismatched. Review in Paystack.")
    db.refresh(row, with_for_update=True)
    if row.status not in ("success", "failed", "reversed") or data["status"] == "reversed":
        row.status = data["status"]
    row.checked_at = dt.datetime.now(dt.timezone.utc)
    db.commit()
    log_audit_event("admin.payout_probe.checked", user_id=admin_id, reference=REFERENCE, status=row.status)
    return snapshot(db)

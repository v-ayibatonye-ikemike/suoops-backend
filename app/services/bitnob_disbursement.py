from dataclasses import asdict
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import BitnobLiveCheckout, StorefrontOrderEscrow, User
from app.services.bitnob_bank import BankIntent, BitnobBank
from app.services.bitnob_checkout import _lock_invoice, _protected_total
from app.services.bitnob_live import BitnobLiveError
from app.services.escrow_service import payout_window_cleared
from app.services.invoice_payment_service import PaymentInitError
from app.services.merchant_payment_policy import merchant_verified, payout_fingerprint, profile_name, utc


def _lock(db: Session, invoice_id: int):
    invoice = _lock_invoice(db, invoice_id)
    row = db.get(BitnobLiveCheckout, invoice_id, populate_existing=True, with_for_update=True)
    if invoice is None or row is None:
        db.rollback()
        raise PaymentInitError("Bitnob order is unavailable.", 404)
    return invoice, row


def submit_approved_bank_transfer(
    db: Session, invoice_id: int, *, action: Literal["release", "refund"],
    bank_code: str | None, account_number: str | None, ownership_evidence: str, gross_kobo: int, reviewer_id: int,
) -> str:
    """Execute a super-admin decision after independent beneficiary review."""
    bank = BitnobBank(settings)
    invoice, row = _lock(db, invoice_id)
    if row.state != "ngn_settlement_review" or row.bank_transfer is not None:
        db.rollback()
        raise PaymentInitError("An existing Bitnob transfer decision must be reconciled.", 409)
    try:
        total = _protected_total(db, invoice, row.reference, funded=True)
        escrow = db.query(StorefrontOrderEscrow).filter_by(invoice_id=invoice_id).one()
        now = datetime.now(timezone.utc)
        if action == "release" and (
            escrow.status != "held" or escrow.held_for_review or not escrow.settle_at or utc(escrow.settle_at) > now
            or not payout_window_cleared(escrow, now)
        ):
            raise PaymentInitError("Bitnob buyer protection has not cleared.", 409)
        expected = total if action == "refund" else escrow.payout_kobo if action == "release" else 0
        if total != row.amount_kobo or gross_kobo <= 0 or gross_kobo != expected or gross_kobo > total:
            raise PaymentInitError("Bitnob entitlement does not match the reviewed amount.", 409)
        destination_fingerprint = None
        if action == "release":
            seller = db.get(User, invoice.issuer_id, populate_existing=True, with_for_update=True)
            if (
                bank_code is not None or account_number is not None or seller is None or not merchant_verified(seller)
                or not seller.bank_name or not seller.account_number or not seller.account_name
                or (seller.payout_frozen_until and utc(seller.payout_frozen_until) > now)
            ):
                raise PaymentInitError("The merchant payout account is not eligible.", 409)
            bank_code = bank.merchant_bank_code(seller.bank_name)
            account_number, approved_name = seller.account_number, seller.account_name
            destination_fingerprint = payout_fingerprint(seller)
        else:
            approved_name = invoice.customer.name
        if not bank_code or not account_number or not ownership_evidence.strip():
            raise PaymentInitError("Verified bank account and ownership evidence are required.", 409)
        beneficiary = bank.verified_beneficiary(bank_code, account_number)
        actual_name = beneficiary.get("account_name")
        if not isinstance(actual_name, str) or not profile_name(approved_name) or (
            profile_name(approved_name) != profile_name(actual_name)
        ):
            raise PaymentInitError("Bitnob bank account holder differs from the verified recipient.", 409)
        reference = f"bank-{row.reference}"
        decision = {
            "action": action, "reference": reference, "reviewer_id": reviewer_id, "gross_kobo": gross_kobo,
            "ownership_evidence": ownership_evidence, "destination_fingerprint": destination_fingerprint,
        }
        row.bank_transfer = decision
        row.state = "bank_transfer_pending"
        db.commit()
    except (BitnobLiveError, PaymentInitError, SQLAlchemyError):
        db.rollback()
        raise

    intent = bank.quote(reference, gross_kobo, beneficiary)
    invoice, row = _lock(db, invoice_id)
    if row.state != "bank_transfer_pending" or row.bank_transfer != decision:
        db.rollback()
        raise PaymentInitError("Bitnob transfer changed during review.", 409)
    row.bank_transfer = {**decision, "intent": asdict(intent)}
    db.commit()

    bank.initialize(intent, beneficiary)
    invoice, row = _lock(db, invoice_id)
    try:
        if row.state != "bank_transfer_pending" or _protected_total(db, invoice, row.reference, funded=True) != total:
            raise PaymentInitError("Bitnob checkout changed before transfer finalization.", 409)
        if action == "release":
            seller = db.get(User, invoice.issuer_id, populate_existing=True, with_for_update=True)
            escrow = db.query(StorefrontOrderEscrow).filter_by(invoice_id=invoice_id).one()
            now = datetime.now(timezone.utc)
            if (
                seller is None or payout_fingerprint(seller) != destination_fingerprint
                or not merchant_verified(seller)
                or (seller.payout_frozen_until and utc(seller.payout_frozen_until) > now)
                or escrow.status != "held" or escrow.held_for_review or not escrow.settle_at
                or utc(escrow.settle_at) > now or not payout_window_cleared(escrow, now)
            ):
                raise PaymentInitError("Merchant or buyer protection changed before Bitnob finalization.", 409)
        bank.finalize(intent)
    finally:
        db.rollback()
    return reconcile_bank_transfer(db, invoice_id)


def reconcile_bank_transfer(db: Session, invoice_id: int) -> str:
    invoice, row = _lock(db, invoice_id)
    if row.state == "bank_transfer_confirmed":
        db.rollback()
        return "bank_transfer_confirmed"
    if not row.bank_transfer or not row.bank_transfer.get("intent"):
        db.rollback()
        raise PaymentInitError("Look up the original Bitnob transfer reference before retrying.", 409)
    try:
        status = BitnobBank(settings).status(BankIntent(**row.bank_transfer["intent"]))
        row.bank_transfer = {**row.bank_transfer, "provider_status": status}
        if row.state == "bank_transfer_pending" and status == "SUCCESS":
            _protected_total(db, invoice, row.reference, funded=True)
            escrow = db.query(StorefrontOrderEscrow).filter_by(invoice_id=invoice_id).one()
            now = datetime.now(timezone.utc)
            if row.bank_transfer["action"] == "release":
                escrow.status = "released"
                escrow.released_at = now
                escrow.transfer_reference = row.bank_transfer["reference"]
                escrow.transfer_provider = "bitnob"
            else:
                escrow.status = "refunded"
                escrow.refunded_at = now
                escrow.refund_reference = row.bank_transfer["reference"]
            row.state = "bank_transfer_confirmed"
        state = row.state
        db.commit()
        return state
    except (BitnobLiveError, PaymentInitError, SQLAlchemyError):
        db.rollback()
        raise

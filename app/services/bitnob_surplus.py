import hashlib
import re
from typing import Literal

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import BitnobLiveDeposit
from app.services.bitnob_disbursement import _lock
from app.services.bitnob_live import BitnobLiveError, _client_credentials, _request, _require_live
from app.services.invoice_payment_service import PaymentInitError

FEE_UNITS = 1_000_000
MIN_NET_UNITS = 1_000_000
UUID_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def _address_digest(address: object) -> str:
    if not isinstance(address, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", address) or not int(address, 16):
        raise BitnobLiveError("A valid Ethereum destination is required.")
    return hashlib.sha256(address.lower().encode()).hexdigest()


def _provider(
    method: Literal["GET", "POST"], path: str, payload: dict[str, object] | None = None,
) -> dict[str, object]:
    credentials = _client_credentials(settings, require_checkout=False)
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as http:
        _require_live(http, credentials)
        return _request(http, credentials, method, path, payload)


def submit_surplus_refund(
    db: Session, invoice_id: int, *, address: str, expected_units: int, evidence: str, reviewer_id: int,
) -> str:
    if settings.ENV != "prod" or not settings.BITNOB_SURPLUS_WITHDRAWALS_ENABLED:
        raise PaymentInitError("Bitnob surplus withdrawals are disabled.", 404)
    digest = _address_digest(address)
    invoice, row = _lock(db, invoice_id)
    if (
        not row.reference.startswith("SUOOPS-USDT-")
        or row.state not in {"ngn_settlement_review", "bank_transfer_pending", "bank_transfer_confirmed"}
        or invoice.status != "paid" or invoice.bitnob_checkout_reference != row.reference
        or not row.conversion or row.surplus_refund is not None
    ):
        db.rollback()
        raise PaymentInitError("There is no unclaimed Bitnob surplus refund.", 409)
    trade = row.conversion
    deposit = db.get(BitnobLiveDeposit, trade["transaction_id"])
    gross = trade["surplus_units"]
    if (
        deposit is None or deposit.invoice_id != invoice_id or gross != deposit.units - trade["units"]
        or gross != expected_units or gross < FEE_UNITS + MIN_NET_UNITS
        or not evidence.strip() or digest == _address_digest(row.address)
    ):
        db.rollback()
        raise PaymentInitError("The surplus or destination needs manual review. No withdrawal was started.", 409)
    reference = f"surplus-{row.reference}"
    net = gross - FEE_UNITS
    row.surplus_refund = {
        "state": "pending", "reference": reference, "net_units": net, "fee_units": FEE_UNITS,
        "destination_digest": digest, "reviewer_id": reviewer_id, "ownership_evidence": evidence,
    }
    db.commit()
    accepted = _provider("POST", "/api/withdrawals", {
        "reference": reference, "currency": "USDT", "chain": "ethereum",
        "amount": str(net), "to_address": address, "description": "Invoice surplus refund",
    })
    transaction_id = accepted.get("transaction_id")
    if (
        not isinstance(transaction_id, str) or not re.fullmatch(UUID_PATTERN, transaction_id)
        or accepted.get("reference") != reference or accepted.get("currency") != "USDT"
        or accepted.get("chain") != "ethereum" or accepted.get("amount") != str(net)
        or accepted.get("status") != "pending" or _address_digest(accepted.get("address")) != digest
    ):
        raise BitnobLiveError("Bitnob withdrawal acceptance does not match the approval.")
    _, row = _lock(db, invoice_id)
    if row.surplus_refund is None or row.surplus_refund.get("reference") != reference:
        db.rollback()
        raise BitnobLiveError("Bitnob withdrawal approval could not be reloaded.")
    row.surplus_refund = {**row.surplus_refund, "transaction_id": transaction_id}
    db.commit()
    return "pending"


def reconcile_surplus_refund(db: Session, invoice_id: int) -> str:
    _, row = _lock(db, invoice_id)
    intent = row.surplus_refund
    if not intent:
        db.rollback()
        raise PaymentInitError("No Bitnob surplus withdrawal was approved.", 409)
    if intent["state"] == "refunded":
        db.rollback()
        return "refunded"
    reference = intent["reference"]
    try:
        if not re.fullmatch(r"surplus-SUOOPS-USDT-[0-9a-f]{32}", reference):
            raise BitnobLiveError("Invalid stored surplus withdrawal reference.")
        transaction_id = intent.get("transaction_id")
        if transaction_id is not None and not re.fullmatch(UUID_PATTERN, transaction_id):
            raise BitnobLiveError("Invalid stored surplus withdrawal transaction ID.")
        transaction = _provider("GET", f"/api/transactions/{transaction_id or reference}")
        candidate_id = transaction.get("transaction_id")
        if (
            transaction.get("reference") != reference or transaction.get("currency") != "USDT"
            or transaction.get("amount") != str(intent["net_units"])
            or not isinstance(candidate_id, str) or not re.fullmatch(UUID_PATTERN, candidate_id)
            or (transaction_id is not None and transaction_id != candidate_id)
        ):
            raise BitnobLiveError("Bitnob surplus withdrawal differs from the approved terms.")
        status = transaction.get("state")
        if status == "SETTLED":
            metadata = transaction.get("metadata")
            if (
                transaction.get("side") != "Debit" or transaction.get("fee") != str(intent["fee_units"])
                or not isinstance(metadata, dict) or metadata.get("chain") != "ethereum"
                or _address_digest(metadata.get("address")) != intent["destination_digest"]
            ):
                raise BitnobLiveError("Bitnob did not verify the surplus withdrawal fee, chain and destination.")
            tx_hash = metadata.get("tx_hash")
            if not isinstance(tx_hash, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
                raise BitnobLiveError("Bitnob has not supplied a valid withdrawal transaction hash.")
            row.surplus_refund = {
                **intent, "state": "refunded", "transaction_id": candidate_id, "tx_hash": tx_hash.lower(),
            }
            db.commit()
            return "refunded"
        if status != "PENDING":
            raise BitnobLiveError("Bitnob surplus withdrawal needs manual reconciliation.")
        if transaction_id is None:
            row.surplus_refund = {**intent, "transaction_id": candidate_id}
            db.commit()
            return "pending"
        db.rollback()
        return "pending"
    except BitnobLiveError:
        db.rollback()
        raise

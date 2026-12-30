"""Apply an explicitly approved manual-fee correction atomically and only once."""

from __future__ import annotations

import argparse
import json

from sqlalchemy.orm import Session

from app.core.audit import hash_entry
from app.db.session import SessionLocal
from app.models import admin_models  # noqa: F401 - register the invoice reviewer foreign key
from app.models.integrity_models import adjust, debited_promo_kobo
from app.models.models import AuditLog, Invoice, User
from app.utils.feature_gate import legacy_manual_fee_kobo

ACTION = "admin.invoices.manual_fee_refund"


def refund_manual_fee(
    db: Session,
    *,
    invoice_id: str,
    issuer_id: int,
    expected_fee_kobo: int,
    expected_refund_kobo: int,
    apply: bool = False,
) -> dict[str, object]:
    if expected_fee_kobo <= 0 or expected_refund_kobo <= 0:
        raise ValueError("The approved original fee and refund must be positive.")

    user = db.query(User).filter(User.id == issuer_id).with_for_update().one()
    invoice = (
        db.query(Invoice)
        .filter(Invoice.invoice_id == invoice_id, Invoice.issuer_id == issuer_id)
        .with_for_update()
        .one()
    )
    if invoice.invoice_type != "revenue" or invoice.channel == "storefront" or invoice.currency != "NGN":
        raise ValueError("Only NGN manual revenue invoices can receive this wallet correction.")

    reference = f"manual-fee-caps-20261127:{invoice_id}"
    previous = (
        db.query(AuditLog)
        .filter(AuditLog.action == ACTION, AuditLog.details["refund_reference"].as_string() == reference)
        .one_or_none()
    )
    if previous is not None:
        details = previous.details or {}
        if (
            details.get("original_fee_kobo") != expected_fee_kobo
            or details.get("refund_kobo") != expected_refund_kobo
            or details.get("issuer_id") != issuer_id
            or invoice.platform_fee_kobo != details.get("net_fee_kobo")
        ):
            raise ValueError("An existing correction does not match this approved refund.")
        return {
            "already_refunded": True,
            "refund_reference": reference,
            "refund_kobo": expected_refund_kobo,
            "wallet_balance_kobo": user.wallet_balance_kobo,
        }

    net_fee_kobo = legacy_manual_fee_kobo(invoice.amount)
    if invoice.platform_fee_kobo != expected_fee_kobo:
        raise ValueError("The stored invoice fee changed; stop and reconcile it before refunding.")
    if expected_fee_kobo - net_fee_kobo != expected_refund_kobo:
        raise ValueError("The current cap does not produce exactly the approved refund.")

    details = {
        "refund_reference": reference,
        "invoice_id": invoice_id,
        "issuer_id": issuer_id,
        "original_fee_kobo": expected_fee_kobo,
        "net_fee_kobo": net_fee_kobo,
        "refund_kobo": expected_refund_kobo,
        "wallet_before_kobo": user.wallet_balance_kobo,
        "wallet_after_kobo": user.wallet_balance_kobo + expected_refund_kobo,
        "source": "recovery_console",
        "reason": "Owner-approved correction to the inclusive manual invoice fee caps.",
    }
    if apply:
        prev_hash = db.query(AuditLog.entry_hash).order_by(AuditLog.id.desc()).limit(1).scalar() or ""
        # Give back promo credit first if the fee was paid with it, so a refund can't turn promo into cash.
        promo = debited_promo_kobo(db, ("invoice_fee", "invoice_fee_on_confirm", "invoice_fee_on_cancel"), invoice_id)
        adjust(user, expected_refund_kobo, "fee_refund", reference=invoice_id, note=reference, promo=promo)
        invoice.platform_fee_kobo = net_fee_kobo
        db.add(
            AuditLog(
                action=ACTION,
                user_id=None,
                status="success",
                details=details,
                prev_hash=prev_hash or None,
                entry_hash=hash_entry(prev_hash, ACTION, None, "success", details),
            )
        )
    return {"applied": apply, **details}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--invoice-id", required=True)
    parser.add_argument("--issuer-id", required=True, type=int)
    parser.add_argument("--expected-fee-kobo", required=True, type=int)
    parser.add_argument("--expected-refund-kobo", required=True, type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with SessionLocal.begin() as db:
        result = refund_manual_fee(
            db,
            invoice_id=args.invoice_id,
            issuer_id=args.issuer_id,
            expected_fee_kobo=args.expected_fee_kobo,
            expected_refund_kobo=args.expected_refund_kobo,
            apply=args.apply,
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()

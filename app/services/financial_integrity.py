"""Daily financial integrity reconciliation.

Each check yields findings keyed by ``(check, subject)``. New findings open an
``IntegrityAlert``; a finding that was resolved but is detected again reopens.
Checks only read financial records; corrections are separate, audited actions.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass, field

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.integrity_models import UNATTRIBUTED, IntegrityAlert, WalletEntry
from app.models.models import Invoice, User, utcnow
from app.models.payment_models import PaymentStatus, PaymentTransaction

logger = logging.getLogger(__name__)

CHECKS = {
    "wallet_drift": "Wallet balance differs from its ledger",
    "unattributed_wallet_change": "Wallet changed without a recorded reason",
    "negative_wallet": "Wallet balance is negative",
    "unverified_topup": "Top-up credit has no matching verified payment",
    "uncredited_topup": "Verified top-up payment was not credited",
    "fee_mismatch": "Recorded invoice fee differs from wallet debits",
}
FEE_KINDS = ("invoice_fee", "invoice_fee_on_confirm", "invoice_fee_on_cancel", "fee_refund")


@dataclass
class Finding:
    check: str
    subject: str
    user_id: int | None
    amount_kobo: int | None
    details: dict = field(default_factory=dict)


def topup_credit_kobo(transaction: PaymentTransaction) -> int:
    """Mirror the webhook: new top-ups carry kobo; legacy packs convert at ₦25 per invoice."""
    metadata = transaction.payment_metadata or {}
    return int(metadata.get("wallet_credit_kobo") or int(metadata.get("invoices_to_add", 0) or 0) * 2500)


def _wallet_findings(db: Session) -> Iterator[Finding]:
    ledger = (
        db.query(WalletEntry.user_id, func.sum(WalletEntry.amount_kobo).label("total"))
        .group_by(WalletEntry.user_id).subquery()
    )
    balance = func.coalesce(User.wallet_balance_kobo, 0)
    recorded = func.coalesce(ledger.c.total, 0)
    for user_id, wallet, total in (
        db.query(User.id, balance, recorded).outerjoin(ledger, ledger.c.user_id == User.id)
        .filter(balance != recorded).all()
    ):
        yield Finding("wallet_drift", f"user:{user_id}", user_id, int(wallet) - int(total),
                      {"balance_kobo": int(wallet), "ledger_kobo": int(total)})
    for user_id, wallet in db.query(User.id, User.wallet_balance_kobo).filter(User.wallet_balance_kobo < 0):
        yield Finding("negative_wallet", f"user:{user_id}", user_id, int(wallet), {"balance_kobo": int(wallet)})
    for entry in db.query(WalletEntry).filter(WalletEntry.kind == UNATTRIBUTED):
        yield Finding("unattributed_wallet_change", f"entry:{entry.id}", entry.user_id, entry.amount_kobo,
                      {"recorded_at": entry.created_at.isoformat()})


def _topup_findings(db: Session, ledger_started_at) -> Iterator[Finding]:
    payments = {
        tx.reference: tx for tx in db.query(PaymentTransaction).filter(
            PaymentTransaction.reference.like("INVPACK-%"), PaymentTransaction.status == PaymentStatus.SUCCESS,
        )
    }
    credited: set[str] = set()
    for entry in db.query(WalletEntry).filter(WalletEntry.kind == "topup"):
        credited.add(entry.reference or "")
        tx = payments.get(entry.reference or "")
        expected = topup_credit_kobo(tx) if tx else None
        if tx is None or tx.user_id != entry.user_id or expected != entry.amount_kobo:
            yield Finding("unverified_topup", f"entry:{entry.id}", entry.user_id, entry.amount_kobo, {
                "reference": entry.reference, "expected_credit_kobo": expected,
                "payment_user_matches": bool(tx and tx.user_id == entry.user_id),
            })
    if ledger_started_at is None:
        return
    for reference, tx in payments.items():
        expected = topup_credit_kobo(tx)
        if expected > 0 and reference not in credited and tx.created_at and tx.created_at >= ledger_started_at:
            yield Finding("uncredited_topup", f"payment:{reference}", tx.user_id, expected, {"reference": reference})


def _fee_findings(db: Session, ledger_started_at) -> Iterator[Finding]:
    if ledger_started_at is None:
        return
    debits = (
        db.query(WalletEntry.reference, func.sum(WalletEntry.amount_kobo).label("total"))
        .filter(WalletEntry.kind.in_(FEE_KINDS)).group_by(WalletEntry.reference).subquery()
    )
    charged = (-func.coalesce(debits.c.total, 0)).label("charged")
    rows = (
        db.query(Invoice.invoice_id, Invoice.issuer_id, Invoice.platform_fee_kobo, charged)
        .outerjoin(debits, debits.c.reference == Invoice.invoice_id)
        .filter(
            Invoice.invoice_type == "revenue", Invoice.currency == "NGN",
            Invoice.platform_fee_kobo.isnot(None), Invoice.online_fee_kobo.is_(None),
            Invoice.bitnob_checkout_reference.is_(None),
            func.coalesce(Invoice.channel, "") != "storefront",
            Invoice.created_at >= ledger_started_at,
            Invoice.platform_fee_kobo != -func.coalesce(debits.c.total, 0),
        )
    )
    for invoice_id, issuer_id, recorded, debited in rows:
        yield Finding("fee_mismatch", f"invoice:{invoice_id}", issuer_id, int(debited) - int(recorded),
                      {"recorded_fee_kobo": int(recorded), "wallet_debits_kobo": int(debited)})


def findings(db: Session) -> list[Finding]:
    started = db.query(func.min(WalletEntry.created_at)).scalar()
    return [*_wallet_findings(db), *_topup_findings(db, started), *_fee_findings(db, started)]


def reconcile(db: Session) -> list[IntegrityAlert]:
    """Record current findings and return alerts that are newly opened or reopened."""
    now = utcnow()
    existing = {(alert.check, alert.subject): alert for alert in db.query(IntegrityAlert).populate_existing()}
    opened: list[IntegrityAlert] = []
    for item in findings(db):
        alert = existing.get((item.check, item.subject))
        if alert is None:
            alert = IntegrityAlert(check=item.check, subject=item.subject, first_seen_at=now)
            db.add(alert)
            opened.append(alert)
        elif alert.resolved_at is not None:
            alert.resolved_at = alert.resolved_by = alert.resolution_note = None
            opened.append(alert)
        alert.user_id, alert.amount_kobo, alert.details, alert.last_seen_at = (
            item.user_id, item.amount_kobo, item.details, now,
        )
    db.commit()
    return opened


def notify_support(alerts: list[IntegrityAlert]) -> bool:
    """Email counts and admin link only; details stay in the admin console."""
    if not alerts:
        return False
    from app.utils.smtp import send_smtp_email

    counts: dict[str, int] = {}
    for alert in alerts:
        counts[alert.check] = counts.get(alert.check, 0) + 1
    lines = [f"- {CHECKS.get(check, check)}: {count}" for check, count in sorted(counts.items())]
    link = "https://support.suoops.com/admin/fraud"
    plain = "New financial integrity alerts need review:\n" + "\n".join(lines) + f"\n\nReview: {link}"
    return send_smtp_email(
        "support@suoops.com", f"{len(alerts)} new financial integrity alert(s)", None, plain,
    )

import subprocess
import sys
from pathlib import Path

import pytest

from app.core.audit import hash_entry
from app.models.models import AuditLog, Customer, Invoice, User
from deploy.operations.refund_manual_fee import ACTION, refund_manual_fee


def test_standalone_operation_registers_invoice_foreign_keys():
    code = (
        "from deploy.operations.refund_manual_fee import Invoice; "
        "print([fk.column for fk in Invoice.__table__.foreign_keys])"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.fixture
def refund_invoice(db_session):
    user = User(name="Refund Business", email="refund@example.test", wallet_balance_kobo=750)
    customer = Customer(name="Refund Customer")
    db_session.add_all([user, customer])
    db_session.flush()
    invoice = Invoice(
        invoice_id="INV-FEE-REFUND",
        issuer_id=user.id,
        customer_id=customer.id,
        amount=1140000,
        currency="NGN",
        invoice_type="revenue",
        status="pending",
        platform_fee_kobo=570000,
    )
    db_session.add(invoice)
    db_session.commit()
    return user, invoice


def _refund(db, user, invoice, **overrides):
    return refund_manual_fee(
        db,
        **{
            "invoice_id": invoice.invoice_id,
            "issuer_id": user.id,
            "expected_fee_kobo": 570000,
            "expected_refund_kobo": 520000,
            **overrides,
        },
    )


def test_refund_credits_wallet_corrects_net_fee_and_audits(db_session, refund_invoice):
    user, invoice = refund_invoice
    result = _refund(db_session, user, invoice, apply=True)
    db_session.commit()
    assert result["refund_kobo"] == 520000
    assert user.wallet_balance_kobo == 520750
    assert invoice.platform_fee_kobo == 50000
    assert invoice.status == "pending"
    audit = db_session.query(AuditLog).filter(AuditLog.action == ACTION).one()
    assert audit.details["original_fee_kobo"] == 570000
    assert audit.details["refund_kobo"] == 520000
    assert audit.entry_hash == hash_entry(audit.prev_hash, ACTION, None, "success", audit.details)


def test_refund_is_idempotent(db_session, refund_invoice):
    user, invoice = refund_invoice
    _refund(db_session, user, invoice, apply=True)
    db_session.commit()
    repeated = _refund(db_session, user, invoice, apply=True)
    db_session.commit()
    assert repeated["already_refunded"] is True
    assert user.wallet_balance_kobo == 520750
    assert db_session.query(AuditLog).filter(AuditLog.action == ACTION).count() == 1


def test_dry_run_does_not_change_balances_or_audit(db_session, refund_invoice):
    user, invoice = refund_invoice
    result = _refund(db_session, user, invoice)
    db_session.commit()
    assert result["applied"] is False
    assert result["wallet_after_kobo"] == 520750
    assert user.wallet_balance_kobo == 750
    assert invoice.platform_fee_kobo == 570000
    assert db_session.query(AuditLog).filter(AuditLog.action == ACTION).count() == 0


@pytest.mark.parametrize(
    "overrides",
    [{"expected_fee_kobo": 500000}, {"expected_refund_kobo": 510000}, {"expected_refund_kobo": -1}],
)
def test_unapproved_or_changed_amount_is_rejected(db_session, refund_invoice, overrides):
    user, invoice = refund_invoice
    with pytest.raises(ValueError):
        _refund(db_session, user, invoice, apply=True, **overrides)
    db_session.rollback()
    assert user.wallet_balance_kobo == 750
    assert invoice.platform_fee_kobo == 570000


@pytest.mark.parametrize(
    "attribute,value", [("channel", "storefront"), ("invoice_type", "expense"), ("currency", "USD")]
)
def test_non_manual_ngn_invoice_is_rejected(db_session, refund_invoice, attribute, value):
    user, invoice = refund_invoice
    setattr(invoice, attribute, value)
    db_session.commit()
    with pytest.raises(ValueError, match="Only NGN manual"):
        _refund(db_session, user, invoice, apply=True)
    db_session.rollback()
    assert user.wallet_balance_kobo == 750


def test_audit_failure_rolls_back_financial_changes(db_session, refund_invoice, monkeypatch):
    user, invoice = refund_invoice
    original_add = db_session.add

    def fail_audit_add(instance):
        if isinstance(instance, AuditLog):
            raise RuntimeError("Audit unavailable")
        original_add(instance)

    monkeypatch.setattr(db_session, "add", fail_audit_add)
    with pytest.raises(RuntimeError, match="Audit unavailable"):
        _refund(db_session, user, invoice, apply=True)
    db_session.rollback()
    assert user.wallet_balance_kobo == 750
    assert invoice.platform_fee_kobo == 570000

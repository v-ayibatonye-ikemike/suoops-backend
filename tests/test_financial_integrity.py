from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.api.routes_admin_auth import get_current_admin
from app.models import models
from app.models.integrity_models import IntegrityAlert, WalletEntry, adjust
from app.models.payment_models import PaymentStatus, PaymentTransaction
from app.services import financial_integrity
from app.services.invoice_service import build_invoice_service
from app.services.payment_provenance import payment_confirmation


def _user(db, email="ledger@example.test", balance=None):
    user = models.User(name="Ledger Biz", email=email, **({} if balance is None else {"wallet_balance_kobo": balance}))
    db.add(user)
    db.commit()
    return user


def _entries(db, user):
    rows = db.query(WalletEntry).filter_by(user_id=user.id).order_by(WalletEntry.id)
    return [(e.kind, e.amount_kobo, e.reference) for e in rows]


def _manual_invoice(db, user, amount=58500):
    return build_invoice_service(db).create_invoice(user.id, {
        "invoice_type": "revenue", "amount": amount, "currency": "NGN", "customer_name": "Buyer",
        "lines": [{"description": "Order", "quantity": 1, "unit_price": amount}],
    })


def _open(db):
    return {(a.check, a.subject) for a in db.query(IntegrityAlert).filter(IntegrityAlert.resolved_at.is_(None))}


def test_every_balance_change_is_ledgered_and_unexplained_changes_are_flagged(db_session):
    user = _user(db_session)
    adjust(user, 500, "admin_credit", admin_id=7)
    db_session.commit()
    user.wallet_balance_kobo += 100
    db_session.commit()
    assert _entries(db_session, user) == [
        ("signup_grant", 10000, None), ("admin_credit", 500, None), ("unattributed", 100, None),
    ]
    assert financial_integrity.reconcile(db_session)
    open_alerts = _open(db_session)
    unexplained = db_session.query(WalletEntry).filter_by(kind="unattributed").one()
    assert ("unattributed_wallet_change", f"entry:{unexplained.id}") in open_alerts
    assert not any(check == "wallet_drift" for check, _ in open_alerts)


def test_rolled_back_adjustments_are_not_recorded(db_session):
    user = _user(db_session, balance=0)
    adjust(user, 900, "admin_credit")
    db_session.rollback()
    user.name = "Renamed"
    db_session.commit()
    assert user.wallet_balance_kobo == 0
    assert _entries(db_session, user) == []


def test_the_same_top_up_cannot_be_credited_twice(db_session):
    user = _user(db_session, balance=0)
    adjust(user, 5000, "topup", reference="INVPACK-1")
    db_session.commit()
    adjust(user, 5000, "topup", reference="INVPACK-1")
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()
    assert user.wallet_balance_kobo == 5000


def test_invoice_fees_are_ledgered_once_and_tampering_is_detected(db_session):
    user = _user(db_session, balance=20000)
    invoice = _manual_invoice(db_session, user)
    assert _entries(db_session, user)[-1] == ("invoice_fee", -11700, invoice.invoice_id)
    assert not [e for e in _entries(db_session, user) if e[0] == "unattributed"]
    financial_integrity.reconcile(db_session)
    assert _open(db_session) == set()
    invoice.platform_fee_kobo = 5000
    db_session.commit()
    financial_integrity.reconcile(db_session)
    alert = db_session.query(IntegrityAlert).filter_by(check="fee_mismatch").one()
    assert alert.subject == f"invoice:{invoice.invoice_id}" and alert.amount_kobo == 6700


def test_top_ups_must_match_verified_payments(db_session):
    user = _user(db_session, balance=0)
    started = models.utcnow() - timedelta(minutes=5)
    db_session.add(WalletEntry(user_id=user.id, amount_kobo=0, kind="opening_balance", created_at=started))
    db_session.commit()
    paid = dict(
        user_id=user.id, amount=5000, plan_before="free", plan_after="free",
        status=PaymentStatus.SUCCESS, customer_email="ledger@example.test",
    )
    db_session.add_all([
        PaymentTransaction(reference="INVPACK-ok", payment_metadata={"wallet_credit_kobo": 500000}, **paid),
        PaymentTransaction(reference="INVPACK-missed", payment_metadata={"wallet_credit_kobo": 125000}, **paid),
    ])
    adjust(user, 500000, "topup", reference="INVPACK-ok")
    adjust(user, 999900, "topup", reference="INVPACK-forged")
    db_session.commit()
    financial_integrity.reconcile(db_session)
    forged = db_session.query(WalletEntry).filter_by(reference="INVPACK-forged").one()
    assert _open(db_session) == {
        ("unverified_topup", f"entry:{forged.id}"), ("uncredited_topup", "payment:INVPACK-missed"),
    }


def test_drift_resolution_is_audited_and_recurrence_reopens(client, db_session, monkeypatch):
    user = _user(db_session)
    db_session.execute(update(models.User).where(models.User.id == user.id).values(wallet_balance_kobo=7000))
    db_session.commit()
    assert [a.check for a in financial_integrity.reconcile(db_session)] == ["wallet_drift"]
    alert = db_session.query(IntegrityAlert).one()
    assert alert.amount_kobo == -3000 and financial_integrity.reconcile(db_session) == []

    admin = SimpleNamespace(id=9, is_super_admin=False)
    monkeypatch.setitem(client.app.dependency_overrides, get_current_admin, lambda: admin)
    listed = client.get("/admin/integrity/alerts").json()
    assert listed["open_by_check"] == {"wallet_drift": 1} and listed["items"][0]["business_name"] == "Ledger Biz"
    note = {"note": "Confirmed balance after support investigation"}
    assert client.post(f"/admin/integrity/alerts/{alert.id}/resolve", json=note).status_code == 403
    admin.is_super_admin = True
    assert client.post(f"/admin/integrity/alerts/{alert.id}/resolve", json={"note": "short"}).status_code == 422
    response = client.post(f"/admin/integrity/alerts/{alert.id}/resolve", json=note)
    assert response.json() == {"resolved": True, "adjustment_kobo": -3000}
    assert _entries(db_session, user)[-1] == ("reconciliation_adjustment", -3000, None)
    assert financial_integrity.reconcile(db_session) == []

    db_session.execute(update(models.User).where(models.User.id == user.id).values(wallet_balance_kobo=6000))
    db_session.commit()
    assert [a.id for a in financial_integrity.reconcile(db_session)] == [alert.id]


def test_receipts_distinguish_provider_confirmed_from_business_recorded_payments(client, db_session):
    user = _user(db_session, balance=20000)
    invoice = _manual_invoice(db_session, user, amount=Decimal("5000"))
    assert payment_confirmation(invoice) is None
    invoice.status = "paid"
    db_session.commit()
    body = client.get(f"/invoices/{invoice.invoice_id}/verify").json()
    assert body["authentic"] is True and body["payment_confirmation"] == "business"
    assert "did not process" in body["payment_confirmation_label"]
    assert client.get(f"/public/invoices/{invoice.invoice_id}").json()["payment_confirmation"] == "business"
    invoice.payment_review_status = "pending"
    assert payment_confirmation(invoice) == "under_review"
    invoice.online_fee_kobo = 100
    assert payment_confirmation(invoice) == "suoops"

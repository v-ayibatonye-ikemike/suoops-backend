"""Anti-GMV-bloat guards: flagged users excluded from money metrics (A) and
low-trust large manual confirmations held for review (B)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.db.session import SessionLocal, get_db
from app.models import models
from app.models.admin_models import AdminUser
from app.services.invoice_service import build_invoice_service

_UNIQ = [0]


def _uniq():
    _UNIQ[0] += 1
    return _UNIQ[0]


def _admin(db):
    admin = AdminUser(
        email=f"gmv-admin{_uniq()}@suoops.com",
        name="GMV Admin",
        hashed_password="unusable",
        is_active=True,
        is_super_admin=True,
        can_view_analytics=True,
        can_view_users=True,
    )
    db.add(admin)
    db.commit()
    db.refresh(admin)
    return admin


def _seller(db, *, flagged=False, created_days=0, login_days=0):
    now = dt.datetime.now(dt.timezone.utc)
    u = models.User(
        name=f"Seller {_uniq()}",
        phone=f"+2349{_uniq():09d}",
        created_at=now - dt.timedelta(days=created_days),
        last_login=now - dt.timedelta(days=login_days),
        flagged_for_review=flagged,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _invoice(db, seller, *, amount, status, channel=None, itype="revenue"):
    cust = models.Customer(name=f"C{_uniq()}", phone=f"+2348{_uniq():09d}")
    db.add(cust)
    db.commit()
    db.refresh(cust)
    inv = models.Invoice(
        invoice_id=f"INV-GMV-{_uniq()}",
        issuer_id=seller.id,
        customer_id=cust.id,
        amount=Decimal(str(amount)),
        status=status,
        invoice_type=itype,
        channel=channel,
        paid_at=dt.datetime.now(dt.timezone.utc) if status == "paid" else None,
    )
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return inv


# ── Part A: flagged users excluded from GMV ──────────────────────────


def test_flagged_user_excluded_from_gmv_summary():
    db = next(get_db())
    admin = _admin(db)
    seller = _seller(db, created_days=90, login_days=1)
    _invoice(db, seller, amount=300000, status="paid")  # counts toward GMV

    client = TestClient(app)
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        gmv_before = client.get("/admin/metrics/summary?period=all").json()["gmv"]
        assert gmv_before >= 300000

        seller.flagged_for_review = True
        db.commit()
        gmv_after = client.get("/admin/metrics/summary?period=all").json()["gmv"]
        assert gmv_after == gmv_before - 300000  # flagged seller's paid revenue dropped
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
        db.close()


# ── Part B: low-trust large manual confirmation held for review ──────


def test_low_trust_large_manual_confirm_recorded_and_queued():
    db = SessionLocal()
    try:
        seller = _seller(db, created_days=1, login_days=1)  # brand-new → low trust
        inv = _invoice(db, seller, amount=600000, status="awaiting_confirmation")
        svc = build_invoice_service(db, user_id=seller.id)
        out = svc.update_status(seller.id, inv.invoice_id, "paid", updated_by_user_id=seller.id)
        db.refresh(inv)
        assert out.status == "paid"
        assert inv.payment_review_status == "pending"
        assert inv.payment_review_reason
        assert inv.status_updated_by_user_id == seller.id
        assert inv.paid_at is not None
        svc.update_status(seller.id, inv.invoice_id, "paid", updated_by_user_id=seller.id)
        assert inv.payment_review_status == "pending"
    finally:
        db.close()


def test_small_manual_confirm_allowed_for_low_trust():
    db = SessionLocal()
    try:
        seller = _seller(db, created_days=1, login_days=1)
        inv = _invoice(db, seller, amount=100000, status="awaiting_confirmation")  # < ₦500k
        svc = build_invoice_service(db, user_id=seller.id)
        out = svc.update_status(seller.id, inv.invoice_id, "paid", updated_by_user_id=seller.id)
        assert out.status == "paid"
    finally:
        db.close()


def test_trusted_seller_large_manual_confirm_allowed():
    db = SessionLocal()
    try:
        seller = _seller(db, created_days=120, login_days=1)  # old + active
        _invoice(db, seller, amount=50000, status="paid")  # prior paid history
        inv = _invoice(db, seller, amount=600000, status="awaiting_confirmation")
        svc = build_invoice_service(db, user_id=seller.id)
        out = svc.update_status(seller.id, inv.invoice_id, "paid", updated_by_user_id=seller.id)
        assert out.status == "paid"
    finally:
        db.close()


def test_force_confirm_bypasses_guard():
    db = SessionLocal()
    try:
        seller = _seller(db, created_days=1, login_days=1)
        inv = _invoice(db, seller, amount=600000, status="awaiting_confirmation")
        svc = build_invoice_service(db, user_id=seller.id)
        out = svc.update_status(seller.id, inv.invoice_id, "paid", updated_by_user_id=None, force=True)
        assert out.status == "paid"
    finally:
        db.close()


def test_admin_force_confirm_endpoint():
    db = next(get_db())
    admin = _admin(db)
    seller = _seller(db, created_days=1, login_days=1)
    inv = _invoice(db, seller, amount=600000, status="awaiting_confirmation")

    client = TestClient(app)
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        r = client.post(f"/admin/invoices/{inv.invoice_id}/force-confirm")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "paid"
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
        db.close()


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_review_is_separate_from_bookkeeping_and_platform_gmv(decision):
    db = SessionLocal()
    admin = _admin(db)
    seller = _seller(db, created_days=1, login_days=1)
    inv = _invoice(db, seller, amount=1140000, status="awaiting_confirmation")
    svc = build_invoice_service(db, user_id=seller.id)
    svc.update_status(seller.id, inv.invoice_id, "paid", updated_by_user_id=seller.id)
    client = TestClient(app)
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        before = client.get("/admin/metrics/summary?period=all").json()["gmv"]
        assert before == 0
        overview = client.get("/admin/metrics").json()
        assert overview["total_revenue_amount"] == 0
        growth = client.get("/admin/metrics/growth").json()
        assert sum(point["value"] for point in growth["gmv_growth"]) == 0
        queue = client.get("/admin/payment-reviews?limit=1").json()
        assert queue["total"] == 1
        assert queue["items"][0]["invoice_id"] == inv.invoice_id
        response = client.post(
            f"/admin/invoices/{inv.invoice_id}/payment-review",
            json={"decision": decision, "note": "Reviewed merchant payment records"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "paid"
        assert response.json()["payment_review_status"] == decision
        db.refresh(inv)
        assert inv.payment_reviewed_by_admin_id == admin.id
        assert inv.payment_reviewed_at
        assert client.get("/admin/payment-reviews").json()["total"] == 0
        after = client.get("/admin/metrics/summary?period=all").json()["gmv"]
        assert after == (1140000 if decision == "approved" else 0)
        repeated = client.post(
            f"/admin/invoices/{inv.invoice_id}/payment-review",
            json={"decision": decision, "note": "Repeated review request"},
        )
        assert repeated.status_code == 200
        assert repeated.json()["payment_review_note"] == "Reviewed merchant payment records"
        if decision == "rejected":
            assert client.post(f"/admin/invoices/{inv.invoice_id}/force-confirm").status_code == 400
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
        db.close()


def test_unapproved_payment_does_not_establish_trusted_history():
    db = SessionLocal()
    try:
        seller = _seller(db, created_days=120, login_days=1)
        prior = _invoice(db, seller, amount=600000, status="paid")
        prior.payment_review_status = "pending"
        db.commit()
        inv = _invoice(db, seller, amount=1140000, status="awaiting_confirmation")
        svc = build_invoice_service(db, user_id=seller.id)
        out = svc.update_status(seller.id, inv.invoice_id, "paid", updated_by_user_id=seller.id)
        assert out.payment_review_status == "pending"
    finally:
        db.close()


def test_payment_review_requires_super_admin():
    db = SessionLocal()
    admin = _admin(db)
    admin.is_super_admin = False
    db.commit()
    client = TestClient(app)
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        assert client.get("/admin/payment-reviews").status_code == 403
        assert client.post(
            "/admin/invoices/INV-NONE/payment-review",
            json={"decision": "approved", "note": "Reviewed records"},
        ).status_code == 403
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
        db.close()


def test_summary_day_period_and_top_invoicers_exclude_flagged():
    db = next(get_db())
    admin = _admin(db)
    busy = _seller(db, created_days=30, login_days=0)
    flagged = _seller(db, flagged=True, created_days=30, login_days=0)
    for _ in range(50):
        _invoice(db, busy, amount=1000, status="paid")
    _invoice(db, busy, amount=500, status="pending")
    for _ in range(60):
        _invoice(db, flagged, amount=1000, status="paid")

    client = TestClient(app)
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        body = client.get("/admin/metrics/summary?period=day").json()
        assert body["period"] == "day" and body["label"] == "Today"
        assert body["previous"]["label"] == "yesterday at this time"
        assert flagged.id not in [t["id"] for t in body["top_invoicers"]]
        top = body["top_invoicers"][0]
        assert top["id"] == busy.id
        assert top["invoices"] == 51
        assert top["invoiced_amount"] == 50500
        assert top["paid_amount"] == 50000
        assert client.get("/admin/metrics/summary?period=all").json()["previous"] is None
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
        db.close()


def test_activity_counts_revenue_only_and_excludes_flagged():
    db = next(get_db())
    admin = _admin(db)
    seller = _seller(db, created_days=30)
    flagged = _seller(db, flagged=True, created_days=30)

    client = TestClient(app)
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        before = client.get("/admin/metrics/activity").json()
        _invoice(db, flagged, amount=1000, status="paid")
        _invoice(db, seller, amount=1000, status="paid", itype="expense")
        _invoice(db, seller, amount=1000, status="pending")
        after = client.get("/admin/metrics/activity").json()

        assert after["today"]["total"] == before["today"]["total"] + 1
        assert after["active_users_today"] == before["active_users_today"] + 1
        assert len(after["daily_trend"]) == 30
        assert after["daily_trend"][-1]["total"] == before["daily_trend"][-1]["total"] + 1
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
        db.close()


def test_businesses_churned_means_previously_active_now_silent():
    db = next(get_db())
    admin = _admin(db)
    churned = _seller(db, created_days=200)
    old = _invoice(db, churned, amount=1000, status="paid")
    old.created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)
    db.commit()
    never = _seller(db, created_days=200)

    client = TestClient(app)
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        body = client.get("/admin/businesses?risk_filter=churned&page_size=100").json()
        ids = [b["id"] for b in body["businesses"]]
        assert churned.id in ids and never.id not in ids
        assert body["summary"]["churned"] >= 1

        body = client.get("/admin/businesses?risk_filter=never_invoiced&page_size=100").json()
        ids = [b["id"] for b in body["businesses"]]
        assert never.id in ids and churned.id not in ids
    finally:
        app.dependency_overrides.pop(get_current_admin, None)
        db.close()

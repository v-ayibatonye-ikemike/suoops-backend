"""New-business lifecycle: honest copy, celebrations isolation, UTM capture, onboarding, funnel, admin ping."""

from __future__ import annotations

import datetime as dt
import itertools
import re
from decimal import Decimal
from pathlib import Path

import pytest

from app.api import routes_auth
from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.models import models
from app.models.admin_models import AdminUser
from app.services import lifecycle_content, lifecycle_messages
from app.services.invoice_service import build_invoice_service
from app.workers.tasks import admin_alert_tasks, engagement_tasks

_n = itertools.count(1)
ROOT = Path(__file__).resolve().parent.parent
STALE = re.compile(r"expir|free invoices?|keep 97|97%|0\.3%|priority support|invoice packs?|pro plan", re.I)
# Transactional emails where an expiry is a real fact (login codes, invitations).
TRANSACTIONAL = {"otp_verification.html", "team_invitation.html"}


def _user(db, **kw):
    n = next(_n)
    kw.setdefault("name", "Ada Obi")
    kw.setdefault("email", f"life{n}@example.com")
    kw.setdefault("business_name", f"Ada Glow {n}")
    user = models.User(**kw)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _invoice(db, user, **kw):
    n = next(_n)
    customer = models.Customer(name=f"Customer {n}", phone=f"+23470{n:08d}")
    db.add(customer)
    db.flush()
    kw.setdefault("status", "pending")
    kw.setdefault("invoice_type", "revenue")
    invoice = models.Invoice(
        invoice_id=f"INV-LIFE-{n}",
        issuer_id=user.id,
        customer_id=customer.id,
        amount=Decimal("5000"),
        **kw,
    )
    db.add(invoice)
    db.commit()
    return invoice


# ── Honest copy ──────────────────────────────────────────────────────


def test_email_templates_make_no_stale_or_urgent_claims():
    for path in sorted((ROOT / "templates" / "email").glob("*.html")):
        if path.name in TRANSACTIONAL:
            continue
        found = STALE.findall(path.read_text())
        assert not found, f"{path.name}: {found}"


def _all_lifecycle_emails(user):
    yield lifecycle_content.welcome(user)
    yield lifecycle_content.verify_phone(user)
    yield lifecycle_content.first_order(user)
    yield lifecycle_content.pricing(user)
    yield lifecycle_content.week_nudge(user, 7)
    yield lifecycle_content.week_nudge(user, 14)
    yield lifecycle_content.store_share(user)
    yield lifecycle_content.winback(user)
    yield lifecycle_content.first_invoice(user)
    yield lifecycle_content.first_store_order(user)
    yield lifecycle_content.first_paid(user, "https://suoops.com/join/ADA123")


@pytest.mark.parametrize("niche", [None, *lifecycle_messages.NICHE_COPY])
def test_lifecycle_copy_is_honest_for_every_niche(db_session, niche):
    user = _user(db_session, business_niche=niche, storefront_slug="ada-glow")
    texts = [
        lifecycle_content.welcome_whatsapp(user),
        lifecycle_content.first_order_whatsapp(user),
        lifecycle_content.week_nudge_whatsapp(user, 7),
        lifecycle_content.week_nudge_whatsapp(user, 14),
        lifecycle_content.first_paid_whatsapp(user, "https://suoops.com/join/ADA123"),
    ]
    for email in _all_lifecycle_emails(user):
        html, plain = lifecycle_messages.render(email, lifecycle_messages.first_name(user), "https://x/unsub")
        texts += [email.subject, html, plain]
    for text in texts:
        assert not STALE.search(text), STALE.search(text)


def test_welcome_is_niche_aware_and_store_link_first(db_session):
    beauty = _user(db_session, business_niche="beauty", storefront_slug="ada-glow", storefront_enabled=True)
    email = lifecycle_content.welcome(beauty)
    _, plain = lifecycle_messages.render(email, "Ada", "https://x/unsub")
    assert "/store/ada-glow" in plain
    assert len(email.bullets) == 3
    assert any("book" in b.lower() for b in email.bullets)
    assert lifecycle_messages.pricing_line() in plain


# ── First payment celebration must never break mark-paid ─────────────


def test_mark_paid_survives_celebration_queue_failure(db_session, monkeypatch):
    def broken(*a, **k):
        raise ConnectionError("broker down")

    monkeypatch.setattr(engagement_tasks.celebrate_milestone, "delay", broken)
    monkeypatch.setattr("app.services.referral_rewards.on_invoice_paid", lambda *a, **k: None)
    user = _user(db_session, created_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=120))
    invoice = _invoice(db_session, user)

    service = build_invoice_service(db_session, user_id=user.id)
    out = service.update_status(user.id, invoice.invoice_id, "paid", updated_by_user_id=user.id)

    assert out.status == "paid"


def test_mark_paid_queues_first_paid_celebration(db_session, monkeypatch):
    queued = []
    monkeypatch.setattr(engagement_tasks.celebrate_milestone, "delay", lambda *a: queued.append(a))
    monkeypatch.setattr("app.services.referral_rewards.on_invoice_paid", lambda *a, **k: None)
    user = _user(db_session, created_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=120))
    invoice = _invoice(db_session, user)

    build_invoice_service(db_session, user_id=user.id).update_status(
        user.id,
        invoice.invoice_id,
        "paid",
        updated_by_user_id=user.id,
    )

    assert (user.id, engagement_tasks.CELEBRATE_FIRST_PAID) in queued


# ── UTM capture ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  Instagram  ", "instagram"),
        ("<script>alert(1)</script>", "scriptalert1/script"),
        ("spring\n\tsale  2026", "spring sale 2026"),
        ("", None),
        ("   ", None),
        (None, None),
        (123, None),
        ("x" * 300, "x" * 50),
    ],
)
def test_clean_utm(raw, expected):
    assert lifecycle_messages.clean_utm(raw, 50) == expected


def test_clean_utms_truncates_per_field():
    cleaned = lifecycle_messages.clean_utms({"utm_source": "a" * 80, "utm_campaign": "b" * 300, "other": "x"})
    assert cleaned["utm_source"] == "a" * 50
    assert cleaned["utm_campaign"] == "b" * 100
    assert cleaned["utm_term"] is None
    assert "other" not in cleaned


def test_signup_schema_accepts_utm_fields():
    from app.models.schemas.auth import SignupStart

    payload = SignupStart(
        phone="+2348012345678",
        email="a@b.co",
        name="Ada",
        business_name="Ada Glow",
        utm_source="instagram",
        utm_campaign="launch",
    )
    assert payload.model_dump()["utm_source"] == "instagram"


# ── Onboarding complete ──────────────────────────────────────────────


def test_onboarding_complete_is_idempotent(client, db_session):
    user = _user(db_session)
    app.dependency_overrides[routes_auth.get_current_user_id] = lambda: user.id
    try:
        first = client.post("/users/me/onboarding/complete")
        second = client.post("/users/me/onboarding/complete")
        state = client.get("/users/me/activation-state")
    finally:
        app.dependency_overrides.pop(routes_auth.get_current_user_id, None)

    assert first.status_code == 200
    stamp = first.json()["onboarding_completed_at"]
    assert dt.datetime.fromisoformat(stamp).tzinfo is not None
    assert second.json() == {"onboarding_completed_at": stamp}
    assert state.json()["onboarding_completed_at"] == stamp


def test_onboarding_complete_requires_auth(client):
    assert client.post("/users/me/onboarding/complete").status_code in (401, 403)


# ── Admin funnel ─────────────────────────────────────────────────────


def _admin(db):
    admin = AdminUser(
        email=f"funnel{next(_n)}@suoops.com",
        name="Funnel",
        hashed_password="x",
        is_active=True,
        is_super_admin=True,
        can_view_analytics=True,
        can_view_users=True,
    )
    db.add(admin)
    db.commit()
    return admin


def _funnel(client, admin, days=30):
    app.dependency_overrides[get_current_admin] = lambda: admin
    try:
        return client.get(f"/admin/funnel?days={days}")
    finally:
        app.dependency_overrides.pop(get_current_admin, None)


def test_funnel_counts_recent_cohort(client, db_session):
    now = dt.datetime.now(dt.timezone.utc)
    admin = _admin(db_session)
    assert _funnel(client, admin, 0).status_code == 422
    assert _funnel(client, admin, 366).status_code == 422
    before = _funnel(client, admin).json()

    tag = f"camp{next(_n)}"
    _user(db_session, signup_source=f"{tag}-b")
    verified = _user(
        db_session, utm_source=tag, phone_verified=True, business_niche="beauty", business_niche_confirmed_at=now
    )
    store = _user(
        db_session,
        utm_source=tag,
        signup_source="google_ads",
        phone_verified=True,
        storefront_enabled=True,
        storefront_slug=f"live-{tag}",
    )
    _invoice(db_session, verified)
    _invoice(db_session, store, status="paid", paid_at=now)
    _invoice(db_session, store, invoice_type="expense", status="paid", paid_at=now)
    # A manual payment still awaiting review is not a first payment (matches activation-state).
    _invoice(db_session, verified, status="paid", paid_at=now, payment_review_status="pending")
    old = _user(db_session, created_at=now - dt.timedelta(days=90), utm_source=tag)
    _invoice(db_session, old, status="paid", paid_at=now)
    flagged = _user(db_session, flagged_for_review=True, utm_source=tag)
    _invoice(db_session, flagged, status="paid", paid_at=now)

    body = _funnel(client, admin).json()

    assert body["window_days"] == 30
    assert [s["key"] for s in body["stages"]] == [
        "signed_up",
        "verified",
        "niche_chosen",
        "store_live",
        "first_invoice",
        "first_paid",
    ]
    assert [s["label"] for s in body["stages"]] == [
        "Signed up",
        "Verified WhatsApp",
        "Picked business type",
        "Store link live",
        "Sent first invoice",
        "Got first payment",
    ]
    old_counts = {s["key"]: s["count"] for s in before["stages"]}
    delta = {s["key"]: s["count"] - old_counts[s["key"]] for s in body["stages"]}
    assert delta == {
        "signed_up": 3,
        "verified": 2,
        "niche_chosen": 1,
        "store_live": 1,
        "first_invoice": 2,
        "first_paid": 1,
    }
    sources = {row["source"]: row for row in body["by_source"]}
    assert sources[tag] == {"source": tag, "signed_up": 2, "first_invoice": 2, "first_paid": 1}
    assert sources[f"{tag}-b"] == {"source": f"{tag}-b", "signed_up": 1, "first_invoice": 0, "first_paid": 0}


def test_funnel_requires_admin(client):
    assert client.get("/admin/funnel").status_code in (401, 403)


# ── Admin signup ping ────────────────────────────────────────────────


def test_admin_signup_alert_has_context_but_no_sensitive_data(db_session):
    user = _user(
        db_session,
        name="Ada Obi",
        business_name="Ada Glow & Co",
        business_niche="beauty",
        phone="+2348012345678",
        pending_phone="+2348012345678",
        bank_name="Test Bank",
        account_number="0123456789",
        account_name="Ada Obi",
        utm_source="instagram",
        utm_campaign="launch",
        signup_source="social_media",
        created_at=dt.datetime(2026, 3, 2, 22, 30, tzinfo=dt.timezone.utc),
    )

    subject, body = admin_alert_tasks.signup_alert(user)

    assert "Ada Glow & Co" in subject
    for expected in (
        "Owner: Ada",
        "salons and beauty",
        "Source: instagram",
        "campaign=launch",
        "23:30 WAT",
        "support.suoops.com/admin/businesses?q=Ada%20Glow%20%26%20Co",
    ):
        assert expected in body
    for secret in ("0123456789", "Test Bank", "8012345678", "Obi", user.email, "otp", "OTP"):
        assert secret not in body


def test_admin_signup_alert_skipped_when_unconfigured(db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_SIGNUP_ALERT_EMAIL", None)
    user = _user(db_session)
    assert admin_alert_tasks.notify_admin_new_signup(user.id) == {"sent": False, "reason": "not_configured"}


def test_admin_signup_alert_never_raises(db_session, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "ADMIN_SIGNUP_ALERT_EMAIL", "ops@suoops.com")

    def down(*a, **k):
        raise RuntimeError("smtp down")

    monkeypatch.setattr("app.utils.smtp.send_email_with_fallback", down)
    user = _user(db_session)
    assert admin_alert_tasks.notify_admin_new_signup(user.id)["sent"] is False


def test_referral_code_link_points_at_live_signup_page(client, db_session):
    from app.core.config import settings

    user = _user(db_session)
    app.dependency_overrides[routes_auth.get_current_user_id] = lambda: user.id
    try:
        body = client.get("/referrals/code").json()
    finally:
        app.dependency_overrides.pop(routes_auth.get_current_user_id, None)

    assert body["referral_link"] == f"{settings.FRONTEND_URL.rstrip('/')}/register?ref={body['code']}"
    assert "suoops.ng" not in body["referral_link"]

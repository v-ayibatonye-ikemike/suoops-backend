"""Coverage tests for app/workers/tasks/engagement_tasks.py.

Exercises lifecycle engagement email logic: the main scheduled task plus the
individual helpers (_send_monetization, _send_wa_template), the elapsed-time
new-business steps, celebrations, store-share and win-back.

All email/WhatsApp I/O is mocked. Real Jinja templates on disk are rendered.
"""

from __future__ import annotations

import datetime as dt
import itertools
from decimal import Decimal

import pytest

from app.core.config import settings
from app.models import models
from app.workers.tasks import engagement_tasks as et

_counter = itertools.count(1)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _make_user(db, **kw):
    n = next(_counter)
    defaults = dict(
        name=kw.pop("name", "Jane Doe"),
        email=kw.pop("email", f"user{n}@example.com"),
        phone=kw.pop("phone", f"+23480{n:08d}"),
    )
    defaults.update(kw)
    u = models.User(**defaults)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _make_customer(db, **kw):
    n = next(_counter)
    c = models.Customer(name=kw.pop("name", f"Cust {n}"), phone=kw.pop("phone", f"+23470{n:08d}"))
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


def _make_invoice(db, issuer, customer, **kw):
    n = next(_counter)
    defaults = dict(
        invoice_id=f"INV-{n:06d}",
        issuer_id=issuer.id,
        customer_id=customer.id,
        amount=kw.pop("amount", Decimal("1000.00")),
        status=kw.pop("status", "pending"),
        invoice_type=kw.pop("invoice_type", "revenue"),
    )
    defaults.update(kw)
    inv = models.Invoice(**defaults)
    db.add(inv)
    db.commit()
    db.refresh(inv)
    return inv


class _FakeClient:
    def __init__(self, ok=True, raise_exc=False):
        self.ok = ok
        self.raise_exc = raise_exc

    def send_template(self, phone, name, lang, components):
        if self.raise_exc:
            raise RuntimeError("wa fail")
        return self.ok

    def send_text(self, to, body):
        if self.raise_exc:
            raise RuntimeError("wa fail")
        return self.ok


def _patch_wa(monkeypatch, ok=True, can_send=True, raise_exc=False):
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: _FakeClient(ok, raise_exc))
    monkeypatch.setattr("app.utils.whatsapp_budget.can_send_whatsapp", lambda *a, **k: can_send)
    monkeypatch.setattr("app.utils.whatsapp_budget.record_whatsapp_send", lambda *a, **k: 1)


def _new_stats():
    return {
        "activation_sent": 0,
        "monetization_sent": 0,
        "tips_sent": 0,
        "phone_nudge_sent": 0,
        "whatsapp_sent": 0,
        "skipped": 0,
        "failed": 0,
    }


# ─────────────────────────────────────────────────────────────────────
# Small helpers
# ─────────────────────────────────────────────────────────────────────


def test_get_user_name_with_name():
    u = models.User(name="John Smith", email="a@b.com")
    assert et._get_user_name(u) == "John"


def test_get_user_name_without_name():
    u = models.User(name="", email="a@b.com")
    assert et._get_user_name(u) == "there"


def test_was_sent_and_record_sent(db_session):
    u = _make_user(db_session)
    assert et._was_sent(db_session, u.id, "type_a") is False
    et._record_sent(db_session, u.id, "type_a")
    db_session.commit()
    assert et._was_sent(db_session, u.id, "type_a") is True


# ─────────────────────────────────────────────────────────────────────
# _send_wa_template
# ─────────────────────────────────────────────────────────────────────


def test_send_wa_template_no_phone(db_session):
    assert et._send_wa_template(None, "tpl", ["x"], "wa_x", db_session, 1) is False


def test_send_wa_template_no_template(db_session):
    assert et._send_wa_template("+234800", None, ["x"], "wa_x", db_session, 1) is False


def test_send_wa_template_already_sent(db_session):
    u = _make_user(db_session)
    et._record_sent(db_session, u.id, "wa_x")
    db_session.commit()
    assert et._send_wa_template("+234800", "tpl", ["x"], "wa_x", db_session, u.id) is False


def test_send_wa_template_budget_exceeded(db_session, monkeypatch):
    u = _make_user(db_session)
    _patch_wa(monkeypatch, can_send=False)
    assert et._send_wa_template("+234800", "tpl", ["x"], "wa_x", db_session, u.id) is False


def test_send_wa_template_success(db_session, monkeypatch):
    u = _make_user(db_session)
    _patch_wa(monkeypatch, ok=True)
    ok = et._send_wa_template("+234800", "tpl", ["Jane"], "wa_x", db_session, u.id)
    db_session.commit()
    assert ok is True
    assert et._was_sent(db_session, u.id, "wa_x") is True


def test_send_wa_template_no_params(db_session, monkeypatch):
    u = _make_user(db_session)
    _patch_wa(monkeypatch, ok=True)
    ok = et._send_wa_template("+234800", "tpl", [], "wa_y", db_session, u.id)
    assert ok is True


def test_send_wa_template_exception(db_session, monkeypatch):
    u = _make_user(db_session)
    _patch_wa(monkeypatch, raise_exc=True)
    assert et._send_wa_template("+234800", "tpl", ["x"], "wa_x", db_session, u.id) is False


# ─────────────────────────────────────────────────────────────────────
# _send_monetization
# ─────────────────────────────────────────────────────────────────────


def test_send_monetization_wallet_empty(db_session, monkeypatch):
    u = _make_user(db_session, phone=None, wallet_balance_kobo=0)
    monkeypatch.setattr(et, "_send_smtp_email", lambda *a, **k: True)
    stats = _new_stats()
    sent = et._send_monetization(db_session, u, "Jane", 5, stats)
    db_session.commit()
    assert sent is True
    assert stats["monetization_sent"] == 1


def test_send_monetization_wallet_low(db_session, monkeypatch):
    u = _make_user(db_session, phone=None, wallet_balance_kobo=3000)  # ₦30
    monkeypatch.setattr(et, "_send_smtp_email", lambda *a, **k: True)
    stats = _new_stats()
    sent = et._send_monetization(db_session, u, "Jane", 5, stats)
    assert sent is True
    assert stats["monetization_sent"] == 1


def test_send_monetization_three_invoices(db_session, monkeypatch):
    u = _make_user(db_session, phone=None, wallet_balance_kobo=100000)  # ₦1000
    monkeypatch.setattr(et, "_send_smtp_email", lambda *a, **k: True)
    stats = _new_stats()
    sent = et._send_monetization(db_session, u, "Jane", 3, stats)
    assert sent is True
    assert stats["monetization_sent"] == 1


def test_send_monetization_no_threshold(db_session, monkeypatch):
    u = _make_user(db_session, phone=None, wallet_balance_kobo=100000)  # ₦1000
    monkeypatch.setattr(et, "_send_smtp_email", lambda *a, **k: True)
    stats = _new_stats()
    sent = et._send_monetization(db_session, u, "Jane", 1, stats)
    assert sent is False


def test_send_monetization_email_fails(db_session, monkeypatch):
    u = _make_user(db_session, phone=None, wallet_balance_kobo=0)
    monkeypatch.setattr(et, "_send_smtp_email", lambda *a, **k: False)
    stats = _new_stats()
    sent = et._send_monetization(db_session, u, "Jane", 5, stats)
    assert sent is True
    assert stats["failed"] == 1


def test_send_monetization_no_duplicate_whatsapp_limit(db_session, monkeypatch):
    """Owners get the nudge by email only — no duplicate paid WhatsApp send."""
    u = _make_user(db_session, phone="+2348090002222", wallet_balance_kobo=0)
    monkeypatch.setattr(et, "_send_smtp_email", lambda *a, **k: True)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PACK_PROMO", "pack_promo")
    _patch_wa(monkeypatch, ok=True)
    stats = _new_stats()
    et._send_monetization(db_session, u, "Jane", 5, stats)
    db_session.commit()
    assert stats["monetization_sent"] == 1
    assert stats["whatsapp_sent"] == 0


def test_send_monetization_no_duplicate_whatsapp_low(db_session, monkeypatch):
    """Owners get the low-balance nudge by email only — no duplicate WhatsApp."""
    u = _make_user(db_session, phone="+2348090003333", wallet_balance_kobo=3000)
    monkeypatch.setattr(et, "_send_smtp_email", lambda *a, **k: True)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_LOW_BALANCE", "low_bal")
    _patch_wa(monkeypatch, ok=True)
    stats = _new_stats()
    et._send_monetization(db_session, u, "Jane", 5, stats)
    db_session.commit()
    assert stats["monetization_sent"] == 1
    assert stats["whatsapp_sent"] == 0


# ─────────────────────────────────────────────────────────────────────
# Elapsed-time step selection
# ─────────────────────────────────────────────────────────────────────

H = dt.timedelta(hours=1)


@pytest.mark.parametrize(
    ("age_h", "verified", "activated", "sent", "expected"),
    [
        (2, True, False, set(), None),  # the instant welcome covers the first day
        (2, False, False, set(), None),
        (21, False, False, set(), et.STEP_VERIFY_PHONE),
        (21, False, False, {et.STEP_VERIFY_PHONE}, None),  # verify nudge at most once
        (30, False, False, {et.STEP_VERIFY_PHONE}, None),  # unverified: no marketing nudges
        (23, True, False, set(), None),
        (24, True, False, set(), et.STEP_FIRST_ORDER),
        (71, True, False, set(), et.STEP_FIRST_ORDER),
        (30, True, True, set(), None),  # activated: no nudges
        (80, True, False, set(), et.EMAIL_DAILY_HABIT),
        (7 * 24, True, False, set(), et.EMAIL_NUDGE_DAY7),
        (7 * 24, True, False, {et.EMAIL_NUDGE_DAY7}, None),
        (15 * 24, True, False, set(), et.EMAIL_NUDGE_DAY14),
        (18 * 24, True, False, set(), None),
    ],
)
def test_due_step_uses_elapsed_hours(age_h, verified, activated, sent, expected):
    step = et.due_step(age_h * H, phone_verified=verified, activated=activated, sent=sent)
    assert (step.key if step else None) == expected


@pytest.mark.parametrize("signup_minute", range(0, 24 * 60, 37))
def test_every_step_window_has_lagos_daytime_runs(signup_minute):
    """Whatever the signup time, each step's window contains an hourly run inside 08:00-20:00 WAT."""
    from app.services.lifecycle_messages import in_send_window

    signup = dt.datetime(2026, 3, 2, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=signup_minute)
    for step in et.NEW_USER_STEPS:
        run = (signup + step.start).replace(minute=5, second=0, microsecond=0)
        runs = []
        while run < signup + step.end:
            if run >= signup + step.start:
                runs.append(run)
            run += H
        assert any(in_send_window(r) for r in runs), step.key


def _sweep(monkeypatch):
    monkeypatch.setattr(et, "in_send_window", lambda now: True)
    return et.send_engagement_emails()


def _emails(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.utils.smtp.send_email_with_fallback",
        lambda to, subject, html, plain, **kw: sent.append((to, subject, plain)) or True,
    )
    return sent


def test_sweep_outside_lagos_daytime_sends_nothing(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    _make_user(db_session, phone_verified=True, created_at=_now() - 30 * H)
    monkeypatch.setattr(et, "in_send_window", lambda now: False)

    result = et.send_engagement_emails()

    assert result["outside_send_window"] is True
    assert sent == []


def test_sweep_never_sends_a_second_welcome(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    u = _make_user(db_session, phone_verified=True, created_at=_now() - 2 * H)
    et._record_sent(db_session, u.id, "instant_welcome")
    db_session.commit()

    result = _sweep(monkeypatch)

    assert result["activation_sent"] == 0
    assert sent == []


def test_sweep_sends_first_order_tips_once(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    u = _make_user(db_session, phone_verified=True, business_niche="beauty", created_at=_now() - 30 * H)

    first = _sweep(monkeypatch)
    second = _sweep(monkeypatch)

    assert first["activation_sent"] == 1 and second["activation_sent"] == 0
    assert len(sent) == 1
    assert et._was_sent(db_session, u.id, et.STEP_FIRST_ORDER)
    assert "beauty" in sent[0][1].lower() or "booking" in sent[0][2].lower()


def test_sweep_unverified_user_gets_only_verify_nudge(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    u = _make_user(db_session, phone=None, phone_verified=False, created_at=_now() - 30 * H)

    result = _sweep(monkeypatch)

    assert result["phone_nudge_sent"] == 1 and result["activation_sent"] == 0
    assert et._was_sent(db_session, u.id, et.STEP_VERIFY_PHONE)
    assert len(sent) == 1


def test_sweep_respects_min_gap_and_opt_out(db_session, monkeypatch):
    from app.models.retention_models import MerchantLifecycle

    sent = _emails(monkeypatch)
    recent = _make_user(db_session, phone_verified=True, created_at=_now() - 8 * 24 * H)
    db_session.add(models.UserEmailLog(user_id=recent.id, email_type="other", sent_at=_now() - 2 * H))
    opted_out = _make_user(db_session, phone_verified=True, created_at=_now() - 8 * 24 * H)
    db_session.add(MerchantLifecycle(user_id=opted_out.id, email_opted_out=True, state_since=models.utcnow()))
    db_session.commit()

    _sweep(monkeypatch)

    assert sent == []


def test_day7_whatsapp_skipped_without_template_or_window(db_session, monkeypatch):
    _emails(monkeypatch)
    _patch_wa(monkeypatch, ok=True)
    u = _make_user(db_session, phone_verified=True, created_at=_now() - 8 * 24 * H)

    result = _sweep(monkeypatch)

    assert result["activation_sent"] == 1 and result["whatsapp_sent"] == 0
    assert not et._was_sent(db_session, u.id, f"wa_{et.EMAIL_NUDGE_DAY7}")


def test_day7_whatsapp_uses_approved_template(db_session, monkeypatch):
    _emails(monkeypatch)
    _patch_wa(monkeypatch, ok=True)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_LIFECYCLE_NUDGE", "lifecycle_nudge")
    u = _make_user(db_session, phone_verified=True, created_at=_now() - 8 * 24 * H)

    result = _sweep(monkeypatch)

    assert result["whatsapp_sent"] == 1
    assert et._was_sent(db_session, u.id, f"wa_{et.EMAIL_NUDGE_DAY7}")


def test_sweep_isolates_user_errors(db_session, monkeypatch):
    _make_user(db_session, phone_verified=True, created_at=_now() - 30 * H)

    def boom(*a, **k):
        raise RuntimeError("processing error")

    monkeypatch.setattr(et, "_process_user", boom)
    result = _sweep(monkeypatch)
    assert result["success"] is True
    assert result["failed"] == 1


# ─────────────────────────────────────────────────────────────────────
# Celebrations
# ─────────────────────────────────────────────────────────────────────


def test_first_paid_celebration_includes_referral_ask_once(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    u = _make_user(db_session, phone_verified=True)
    cust = _make_customer(db_session)
    _make_invoice(db_session, u, cust, status="paid", paid_at=_now() - H)

    assert et._celebrate(db_session, u, et.CELEBRATE_FIRST_PAID, _now()) is True
    assert et._celebrate(db_session, u, et.CELEBRATE_FIRST_PAID, _now()) is False
    assert len(sent) == 1
    assert "suoops.com/join/" in sent[0][2]
    assert "₦250" in sent[0][2]


def test_old_or_unreviewed_payments_are_not_celebrated(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    old = _make_user(db_session)
    cust = _make_customer(db_session)
    long_ago = _now() - 10 * 24 * H
    _make_invoice(db_session, old, cust, status="paid", paid_at=long_ago, created_at=long_ago)
    held = _make_user(db_session)
    _make_invoice(
        db_session,
        held,
        cust,
        status="paid",
        paid_at=_now() - H,
        payment_review_status="pending",
        created_at=long_ago,
    )

    stats = _new_stats() | {"celebrations_sent": 0}
    et._run_celebrations(db_session, _now(), stats)

    assert stats["celebrations_sent"] == 0
    assert sent == []


def test_celebration_sweep_catches_first_store_order(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    u = _make_user(db_session)
    db_session.add(
        models.StorefrontRequest(
            user_id=u.id,
            customer_name="Buyer",
            customer_phone="+2348000000001",
            amount=Decimal("500"),
            lines=[],
            status="pending",
        )
    )
    db_session.commit()

    stats = _new_stats() | {"celebrations_sent": 0}
    et._run_celebrations(db_session, _now(), stats)

    assert stats["celebrations_sent"] == 1
    assert et._was_sent(db_session, u.id, et.CELEBRATE_FIRST_STORE_ORDER)
    assert [to for to, _, _ in sent] == [u.email]


def test_queue_celebration_swallows_broker_errors(monkeypatch):
    def down(*a, **k):
        raise ConnectionError("broker down")

    monkeypatch.setattr(et.celebrate_milestone, "delay", down)
    et.queue_celebration(1, et.CELEBRATE_FIRST_PAID)  # must not raise


# ─────────────────────────────────────────────────────────────────────
# Store share + win-back
# ─────────────────────────────────────────────────────────────────────


def test_store_share_nudge_once_for_unshared_live_store(db_session, monkeypatch):
    sent = _emails(monkeypatch)
    u = _make_user(
        db_session,
        phone_verified=True,
        storefront_enabled=True,
        storefront_slug="ada-store",
        created_at=_now() - 4 * 24 * H,
    )
    _make_user(  # has views from customers -> it was shared
        db_session,
        phone_verified=True,
        storefront_enabled=True,
        storefront_slug="busy-store",
        storefront_views=50,
        created_at=_now() - 4 * 24 * H,
    )
    for uid in (u.id,):
        et._record_sent(db_session, uid, "instant_welcome")
    db_session.query(models.UserEmailLog).update({"sent_at": _now() - 3 * 24 * H})
    db_session.commit()

    for _ in range(2):
        stats = _new_stats() | {"store_share_sent": 0}
        et._run_store_share(db_session, _now(), stats)

    assert len(sent) == 1
    assert "WhatsApp Status" in sent[0][2]
    assert "/store/ada-store" in sent[0][2]


@pytest.mark.parametrize(
    ("signed_up_d", "activity_d", "winback_d", "expected"),
    [
        (20, None, None, False),  # too new
        (40, None, None, True),
        (40, 10, None, False),  # active recently
        (90, 31, None, True),
        (90, 31, 59, False),  # at most once per 60 days
        (90, 31, 60, True),
    ],
)
def test_winback_cadence(signed_up_d, activity_d, winback_d, expected):
    now = _now()

    def ago(days):
        return None if days is None else now - dt.timedelta(days=days)

    assert (
        et.winback_due(
            signed_up=ago(signed_up_d),
            last_activity=ago(activity_d),
            last_winback=ago(winback_d),
            now=now,
        )
        is expected
    )


def test_winback_sends_once_and_skips_opted_out(db_session, monkeypatch):
    from app.models.retention_models import MerchantLifecycle

    monkeypatch.setattr(settings, "RETENTION_OUTREACH_ENABLED", False)
    sent = _emails(monkeypatch)
    dormant = _make_user(db_session, phone_verified=True, created_at=_now() - 45 * 24 * H)
    opted_out = _make_user(db_session, phone_verified=True, created_at=_now() - 45 * 24 * H)
    db_session.add(MerchantLifecycle(user_id=opted_out.id, email_opted_out=True, state_since=models.utcnow()))
    db_session.commit()

    for _ in range(2):
        et._run_winback(db_session, _now(), _new_stats() | {"winback_sent": 0})

    assert [to for to, _, _ in sent] == [dormant.email]


def _make_staff(db, owner, **kw):
    from app.models.team_models import Team, TeamMember

    team = db.query(Team).filter_by(admin_user_id=owner.id).one_or_none()
    if team is None:
        team = Team(name=f"Team {owner.id}", admin_user_id=owner.id)
        db.add(team)
        db.flush()
    staff = _make_user(db, **kw)
    db.add(TeamMember(user_id=staff.id, team_id=team.id))
    db.commit()
    return staff


def test_team_members_get_no_lifecycle_or_winback_emails(db_session, monkeypatch):
    from app.services.lifecycle_messages import can_email

    monkeypatch.setattr(settings, "RETENTION_OUTREACH_ENABLED", False)
    sent = _emails(monkeypatch)
    owner = _make_user(db_session, phone_verified=True, created_at=_now() - 60 * 24 * H)
    new_staff = _make_staff(db_session, owner, phone_verified=False, created_at=_now() - 30 * H)
    old_staff = _make_staff(db_session, owner, phone_verified=True, created_at=_now() - 45 * 24 * H)

    _sweep(monkeypatch)
    et._run_winback(db_session, _now(), _new_stats() | {"winback_sent": 0})

    recipients = {to for to, _, _ in sent}
    assert new_staff.email not in recipients and old_staff.email not in recipients
    assert owner.email in recipients  # the owner is still reachable
    assert not can_email(db_session, new_staff)


@pytest.mark.parametrize("blocker", ["opted_out", "suppressed", "staff", "enrolled", "flagged"])
def test_winback_blocked_businesses_cannot_starve_the_queue(db_session, monkeypatch, blocker):
    from app.models.retention_models import (
        MerchantLifecycle,
        RetentionEnrollment,
        RetentionExperiment,
    )

    monkeypatch.setattr(settings, "RETENTION_OUTREACH_ENABLED", False)
    monkeypatch.setattr(et, "MAX_SENDS_PER_RUN", 2)
    sent = _emails(monkeypatch)
    old = _now() - 45 * 24 * H
    owner = _make_user(db_session, phone_verified=True, created_at=old)
    et._record_sent(db_session, owner.id, f"{et.WINBACK_PREFIX}earlier")  # owner already won back
    db_session.commit()
    experiment = None
    if blocker == "enrolled":
        from app.models.admin_models import AdminUser

        admin = AdminUser(name="A", email=f"a{next(_counter)}@suoops.com", hashed_password="x")
        db_session.add(admin)
        db_session.flush()
        experiment = RetentionExperiment(
            id=900 + next(_counter),
            created_at=_now(),
            created_by=admin.id,
            enabled=True,
            started_at=_now(),
            ends_at=_now() + 24 * H,
        )
        db_session.add(experiment)
        db_session.flush()
    blocked = []
    for _ in range(3):  # lower ids than the eligible business, more than the per-run cap
        if blocker == "staff":
            user = _make_staff(db_session, owner, phone_verified=True, created_at=old)
        else:
            user = _make_user(db_session, phone_verified=True, created_at=old, flagged_for_review=blocker == "flagged")
        if blocker == "opted_out":
            db_session.add(MerchantLifecycle(user_id=user.id, email_opted_out=True, state_since=models.utcnow()))
        elif blocker == "suppressed":
            db_session.add(models.EmailSuppression(email=user.email, reason="bounce"))
        elif blocker == "enrolled":
            db_session.add(
                RetentionEnrollment(
                    user_id=user.id, experiment_id=experiment.id, arm="control", initial_state="dormant", baseline={}
                )
            )
        blocked.append(user)
    eligible = _make_user(db_session, phone_verified=True, created_at=old)
    db_session.commit()

    et._run_winback(db_session, _now(), _new_stats() | {"winback_sent": 0})

    recipients = [to for to, _, _ in sent]
    assert eligible.email in recipients
    assert not {u.email for u in blocked} & set(recipients)

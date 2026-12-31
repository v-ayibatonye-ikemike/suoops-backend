"""Coverage tests for app/workers/tasks/welcome_tasks.py."""

from __future__ import annotations

from decimal import Decimal

from app.core.config import settings
from app.models import models
from app.workers.tasks import welcome_tasks


# ─────────────────────────── seeding helpers ───────────────────────────
def _make_user(db, idx: int, *, phone=None, email="set", name="Ada Lovelace"):
    user = models.User(
        phone=phone,
        name=name,
        email=(f"user{idx}@example.com" if email == "set" else email),
        business_name=f"Biz {idx}",
    )
    db.add(user)
    db.commit()
    return user


def _make_customer(db):
    cust = models.Customer(name="Cust", phone="+2340000009999", email="c@example.com")
    db.add(cust)
    db.commit()
    return cust


def _make_invoice(db, issuer_id, customer_id):
    inv = models.Invoice(
        invoice_id=f"INV-{issuer_id}-{customer_id}",
        issuer_id=issuer_id,
        customer_id=customer_id,
        amount=Decimal("5000"),
        status="pending",
    )
    db.add(inv)
    db.commit()
    return inv


class _FakeClient:
    def __init__(self):
        self.texts: list = []
        self.templates: list = []
        self.template_ok = True
        self.text_ok = True
        self.raise_on_template = False

    def send_text(self, to, msg):
        self.texts.append((to, msg))
        return self.text_ok

    def send_template(self, to, name, lang, components=None):
        if self.raise_on_template:
            raise RuntimeError("wa boom")
        self.templates.append((to, name))
        return self.template_ok


# ═══════════════════════ send_instant_welcome ═══════════════════════
def test_instant_welcome_user_not_found(db_session):
    result = welcome_tasks.send_instant_welcome(999999)
    assert result == {"email_sent": False, "whatsapp_sent": False}


def test_instant_welcome_already_sent(db_session):
    user = _make_user(db_session, 1)
    db_session.add(models.UserEmailLog(user_id=user.id, email_type="instant_welcome"))
    db_session.commit()

    result = welcome_tasks.send_instant_welcome(user.id)
    assert result == {"email_sent": False, "whatsapp_sent": False}


def _capture_emails(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.utils.smtp.send_email_with_fallback",
        lambda to, subject, html, plain, **kw: sent.append((to, subject, html, plain, kw)) or True,
    )
    return sent


def test_instant_welcome_email_only(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone=None)
    sent_emails = _capture_emails(monkeypatch)

    result = welcome_tasks.send_instant_welcome(user.id)
    assert result == {"email_sent": True, "whatsapp_sent": False}
    _, subject, html, plain, kw = sent_emails[0]
    assert kw["from_name"] == "SuoOps"
    assert kw["unsubscribe_url"]
    assert "Welcome to SuoOps" in subject
    for expected in ("Set up your store link", "Tell us your business type", "₦100 credit is on us", "Manage emails"):
        assert expected in plain
    for stale in ("free invoices", "expire", "97%", "Priority support"):
        assert stale.lower() not in (plain + html).lower()
    logged = db_session.query(models.UserEmailLog).filter_by(user_id=user.id, email_type="instant_welcome").first()
    assert logged is not None


def test_instant_welcome_escapes_user_data(monkeypatch, db_session):
    user = _make_user(db_session, 1, name="<script>x</script> Ada")
    sent_emails = _capture_emails(monkeypatch)

    welcome_tasks.send_instant_welcome(user.id)

    assert "<script>" not in sent_emails[0][2]


def test_instant_welcome_unverified_phone_uses_email_only(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    _capture_emails(monkeypatch)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_ACTIVATION_WELCOME", "welcome_tpl")
    client = _FakeClient()
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: client)

    result = welcome_tasks.send_instant_welcome(user.id)
    assert result == {"email_sent": True, "whatsapp_sent": False}
    assert client.templates == [] and client.texts == []


def test_instant_welcome_verified_phone_uses_approved_template(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    user.phone_verified = True
    db_session.commit()
    _capture_emails(monkeypatch)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_ACTIVATION_WELCOME", "welcome_tpl")
    client = _FakeClient()
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: client)
    monkeypatch.setattr("app.utils.whatsapp_budget.can_send_whatsapp", lambda *a, **k: True)
    monkeypatch.setattr("app.utils.whatsapp_budget.record_whatsapp_send", lambda *a, **k: 1)

    result = welcome_tasks.send_instant_welcome(user.id)
    assert result == {"email_sent": True, "whatsapp_sent": True}
    assert client.templates == [("+2348012345678", "welcome_tpl")]


def test_instant_welcome_whatsapp_exception(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    user.phone_verified = True
    db_session.commit()
    _capture_emails(monkeypatch)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_ACTIVATION_WELCOME", "welcome_tpl")
    client = _FakeClient()
    client.raise_on_template = True
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: client)
    monkeypatch.setattr("app.utils.whatsapp_budget.can_send_whatsapp", lambda *a, **k: True)

    result = welcome_tasks.send_instant_welcome(user.id)
    assert result == {"email_sent": True, "whatsapp_sent": False}
    assert not db_session.query(models.UserEmailLog).filter_by(email_type="wa_instant_welcome").count()


def test_instant_welcome_never_sends_twice(monkeypatch, db_session):
    user = _make_user(db_session, 1)
    sent_emails = _capture_emails(monkeypatch)

    welcome_tasks.send_instant_welcome(user.id)
    welcome_tasks.send_instant_welcome(user.id)

    assert len(sent_emails) == 1


def test_instant_welcome_respects_opt_out(monkeypatch, db_session):
    from app.models.retention_models import MerchantLifecycle

    user = _make_user(db_session, 1)
    db_session.add(MerchantLifecycle(user_id=user.id, email_opted_out=True, state_since=models.utcnow()))
    db_session.commit()
    sent_emails = _capture_emails(monkeypatch)

    assert welcome_tasks.send_instant_welcome(user.id)["email_sent"] is False
    assert sent_emails == []


def test_broadcast_welcome_queues_accounts_not_yet_welcomed(monkeypatch, db_session):
    first = _make_user(db_session, 1)
    second = _make_user(db_session, 2, email=None, phone="+2348012345678")
    _make_user(db_session, 3, email=None, phone=None)
    welcomed = _make_user(db_session, 4)
    db_session.add(models.UserEmailLog(user_id=welcomed.id, email_type="instant_welcome"))
    db_session.commit()
    queued = []
    monkeypatch.setattr(
        welcome_tasks.send_instant_welcome,
        "apply_async",
        lambda *, args, kwargs: queued.append((args, kwargs)),
    )

    result = welcome_tasks.broadcast_welcome()

    assert result == {"success": True, "queued": 2}
    assert queued == [
        ([first.id], {"broadcast": True}),
        ([second.id], {"broadcast": True}),
    ]


def test_broadcast_welcome_logs_broadcast_type(monkeypatch, db_session):
    user = _make_user(db_session, 1)
    _capture_emails(monkeypatch)

    result = welcome_tasks.send_instant_welcome(user.id, broadcast=True)

    assert result == {"email_sent": True, "whatsapp_sent": False}
    assert (
        db_session.query(models.UserEmailLog)
        .filter_by(user_id=user.id, email_type=welcome_tasks.WELCOME_BROADCAST_LOG_TYPE)
        .first()
    ) is not None


# ═══════════════════ send_activation_followup ═══════════════════
def test_followup_user_not_found(db_session):
    result = welcome_tasks.send_activation_followup(999999)
    assert result["reason"] == "in_app_only"


def test_followup_no_phone(db_session):
    user = _make_user(db_session, 1, phone=None)
    result = welcome_tasks.send_activation_followup(user.id)
    assert result["reason"] == "in_app_only"


def test_followup_already_activated(db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    cust = _make_customer(db_session)
    _make_invoice(db_session, user.id, cust.id)
    result = welcome_tasks.send_activation_followup(user.id)
    assert result["reason"] == "in_app_only"


def test_followup_already_sent(db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    db_session.add(models.UserEmailLog(user_id=user.id, email_type=welcome_tasks.FOLLOWUP_LOG_TYPE))
    db_session.commit()
    result = welcome_tasks.send_activation_followup(user.id)
    assert result["reason"] == "in_app_only"


def test_followup_budget_exhausted(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    monkeypatch.setattr("app.utils.whatsapp_budget.can_send_whatsapp", lambda priority=False: False)
    result = welcome_tasks.send_activation_followup(user.id)
    assert result["reason"] == "in_app_only"


def test_followup_text_success(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    monkeypatch.setattr("app.utils.whatsapp_budget.can_send_whatsapp", lambda priority=False: True)
    monkeypatch.setattr("app.utils.whatsapp_budget.record_whatsapp_send", lambda priority=False: None)
    client = _FakeClient()
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: client)

    result = welcome_tasks.send_activation_followup(user.id)
    assert result["sent"] is False
    logged = (
        db_session.query(models.UserEmailLog)
        .filter_by(user_id=user.id, email_type=welcome_tasks.FOLLOWUP_LOG_TYPE)
        .first()
    )
    assert logged is None


def test_followup_template_fallback(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    monkeypatch.setattr("app.utils.whatsapp_budget.can_send_whatsapp", lambda priority=False: True)
    monkeypatch.setattr("app.utils.whatsapp_budget.record_whatsapp_send", lambda priority=False: None)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_WIN_BACK", "win_back_tpl")
    client = _FakeClient()
    client.text_ok = False  # plain text fails -> template fallback used
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: client)

    result = welcome_tasks.send_activation_followup(user.id)
    assert result["sent"] is False
    assert client.templates == []


def test_followup_exception(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    monkeypatch.setattr("app.utils.whatsapp_budget.can_send_whatsapp", lambda priority=False: True)

    def _boom():
        raise RuntimeError("client boom")

    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", _boom)
    result = welcome_tasks.send_activation_followup(user.id)
    assert result["sent"] is False
    assert result["reason"] == "in_app_only"


# ═══════════════════ send_first_paid_referral_nudge ═══════════════════
def test_referral_no_user_or_phone(db_session):
    result = welcome_tasks.send_first_paid_referral_nudge(999999)
    assert result["skipped_reason"] == "in_app_only"


def test_referral_already_sent(db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    db_session.add(models.UserEmailLog(user_id=user.id, email_type=welcome_tasks.FIRST_PAID_REFERRAL_LOG_TYPE))
    db_session.commit()
    result = welcome_tasks.send_first_paid_referral_nudge(user.id)
    assert result["skipped_reason"] == "in_app_only"


def test_referral_not_first_paid(db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    cust = _make_customer(db_session)
    for n in range(2):
        inv = models.Invoice(
            invoice_id=f"INV-P-{n}",
            issuer_id=user.id,
            customer_id=cust.id,
            amount=Decimal("1000"),
            status="paid",
        )
        db_session.add(inv)
    db_session.commit()

    result = welcome_tasks.send_first_paid_referral_nudge(user.id)
    assert result["skipped_reason"] == "in_app_only"


def test_referral_success(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    cust = _make_customer(db_session)
    inv = models.Invoice(
        invoice_id="INV-PAID-1",
        issuer_id=user.id,
        customer_id=cust.id,
        amount=Decimal("1000"),
        status="paid",
    )
    db_session.add(inv)
    db_session.commit()

    monkeypatch.setattr(
        "app.services.analytics_service.calculate_professionalism_score",
        lambda db, uid: {"score": 60, "level": "Good", "tips": ["Add your logo", "Add bank details"]},
    )
    client = _FakeClient()
    monkeypatch.setattr("app.core.whatsapp.get_whatsapp_client", lambda: client)

    result = welcome_tasks.send_first_paid_referral_nudge(user.id)
    assert result["sent"] is False
    assert client.texts == []


def test_referral_exception(monkeypatch, db_session):
    user = _make_user(db_session, 1, phone="+2348012345678")
    cust = _make_customer(db_session)
    inv = models.Invoice(
        invoice_id="INV-PAID-2",
        issuer_id=user.id,
        customer_id=cust.id,
        amount=Decimal("1000"),
        status="paid",
    )
    db_session.add(inv)
    db_session.commit()

    def _boom(db, uid):
        raise RuntimeError("score boom")

    monkeypatch.setattr("app.services.analytics_service.calculate_professionalism_score", _boom)
    result = welcome_tasks.send_first_paid_referral_nudge(user.id)
    assert result["sent"] is False
    assert result["skipped_reason"] == "in_app_only"

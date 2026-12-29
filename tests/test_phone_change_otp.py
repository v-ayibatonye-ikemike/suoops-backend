"""Changing the login phone requires a step-up OTP (a hijacked session must not
be able to silently point the phone at an attacker's number)."""

import json
import secrets
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.api.main import app
from app.services.otp_service import OTPService

client = TestClient(app)


def _num_phone() -> str:
    return "+23480" + f"{secrets.randbelow(10**8):08d}"


def _otp(identifier: str, purpose: str) -> str:
    raw = OTPService()._store.get(f"otp:{purpose}:{identifier}")  # type: ignore[attr-defined]
    assert raw is not None, f"no OTP for {purpose}:{identifier}"
    return json.loads(raw)["code"]


def _signup(phone: str) -> str:
    client.post(
        "/auth/signup/request",
        json={
            "phone": phone,
            "email": f"{phone.lstrip('+')}@example.com",
            "name": "PhoneUser",
            "business_name": "Phone Biz",
            "accept_terms": True,
        },
    )
    v = client.post(
        "/auth/signup/verify",
        json={
            "phone": phone,
            "otp": _otp(phone, "signup"),
            "bank_name": "GTBank",
            "account_number": "0123456789",
            "account_name": "Phone User",
        },
    )
    assert v.status_code == 200, v.text
    return v.json()["access_token"]


def test_phone_change_requires_step_up_otp(monkeypatch):
    monkeypatch.setattr(OTPService, "_send_email_otp", lambda self, email, otp, purpose: None)
    phone = _num_phone()
    headers = {"Authorization": f"Bearer {_signup(phone)}"}
    new_phone = _num_phone()

    # Changing the phone without an OTP is rejected.
    r = client.post("/users/me/phone", json={"phone": new_phone}, headers=headers)
    assert r.status_code == 401, r.text

    # Request the step-up code (the signup phone isn't proven yet, so it goes to the
    # verified email), then retry with it.
    ro = client.post("/users/me/phone/request-otp", headers=headers)
    assert ro.status_code == 200, ro.text
    r2 = client.post(
        "/users/me/phone",
        json={"phone": new_phone, "otp": _otp(f"{phone.lstrip('+')}@example.com", "phone_change")},
        headers=headers,
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["phone"] == new_phone


def test_phone_change_wrong_otp_rejected():
    phone = _num_phone()
    headers = {"Authorization": f"Bearer {_signup(phone)}"}
    new_phone = _num_phone()
    client.post("/users/me/phone/request-otp", headers=headers)
    r = client.post(
        "/users/me/phone",
        json={"phone": new_phone, "otp": "000000"},
        headers=headers,
    )
    assert r.status_code == 401, r.text


def _signup_as(phone: str, email: str):
    client.post(
        "/auth/signup/request",
        json={"phone": phone, "email": email, "name": "Owner", "business_name": "Biz", "accept_terms": True},
    )
    raw = OTPService()._store.get(f"otp:signup:{phone}")  # type: ignore[attr-defined]
    if raw is None:
        return None
    return client.post(
        "/auth/signup/verify", json={"phone": phone, "otp": json.loads(raw)["code"]},
    )


def _user_by_email(email: str):
    from app.db.session import SessionLocal
    from app.models import models

    with SessionLocal() as db:
        return db.query(models.User).filter(models.User.email == email).one()


def _set_verified(email: str) -> None:
    from app.db.session import SessionLocal
    from app.models import models
    from app.services.phone_claims import confirm_phone

    with SessionLocal() as db:
        user = db.query(models.User).filter(models.User.email == email).one()
        confirm_phone(db, user, user.pending_phone)
        db.commit()


def _headers_for(email: str) -> dict:
    from app.core.security import create_access_token

    return {"Authorization": f"Bearer {create_access_token(str(_user_by_email(email).id), 60, 'free')}"}


def test_signup_only_claims_the_phone_until_it_is_proven():
    phone = _num_phone()
    first, second = f"a{phone[1:]}@example.com", f"b{phone[1:]}@example.com"
    assert _signup_as(phone, first).status_code == 200
    assert _signup_as(phone, second).status_code == 200  # an unproven claim blocks nobody
    for email in (first, second):
        user = _user_by_email(email)
        assert user.phone is None and user.pending_phone == phone
    me = client.get("/users/me", headers=_headers_for(first)).json()
    assert me["phone"] == phone and me["phone_verified"] is False and me["pending_phone"] == phone


def test_a_verified_phone_still_blocks_signup_and_linking():
    phone = _num_phone()
    holder = f"h{phone[1:]}@example.com"
    assert _signup_as(phone, holder).status_code == 200
    _set_verified(holder)
    assert _signup_as(phone, f"x{phone[1:]}@example.com") is None  # rejected before any code is sent

    other = _num_phone()
    headers = {"Authorization": f"Bearer {_signup(other)}"}
    r = client.post("/users/me/phone", json={"phone": phone}, headers=headers)
    assert r.status_code == 400 and "already linked" in r.json()["detail"]


def test_racing_claims_go_to_whoever_proves_the_number_by_code():
    from app.bot.invoice_intent_processor import InvoiceIntentProcessor
    from app.db.session import SessionLocal
    from app.models import models

    phone = _num_phone()
    squatter = f"sq{phone[1:]}@example.com"
    assert _signup_as(phone, squatter).status_code == 200

    me = f"me{phone[1:]}@example.com"
    with SessionLocal() as db:  # an email-only account linking its first phone
        db.add(models.User(name="Me", email=me))
        db.commit()
    headers = _headers_for(me)
    r = client.post("/users/me/phone", json={"phone": phone}, headers=headers)
    assert r.status_code == 200, r.text
    assert _user_by_email(squatter).pending_phone == phone  # neither owns it yet
    assert _user_by_email(me).phone is None and _user_by_email(me).pending_phone == phone

    # Two accounts claim it, so a WhatsApp message from the number can't say whose it is.
    with SessionLocal() as db:
        assert InvoiceIntentProcessor(db=db, client=MagicMock())._resolve_issuer_id(phone) is None
    assert _user_by_email(me).phone is None

    bad = client.post("/users/me/phone/verify", json={"phone": phone, "otp": "000000"}, headers=headers)
    assert bad.status_code == 400
    assert client.post("/users/me/phone/send-otp", headers=headers).status_code == 200
    ok = client.post(
        "/users/me/phone/verify", json={"phone": phone, "otp": _otp(phone, "phone_verify")}, headers=headers,
    )
    assert ok.status_code == 200, ok.text
    winner, loser = _user_by_email(me), _user_by_email(squatter)
    assert winner.phone == phone and winner.phone_verified and winner.pending_phone is None
    assert loser.phone is None and loser.pending_phone is None


def test_a_sole_recent_claim_is_proven_by_whatsapp_and_drops_stale_rivals():
    import datetime as dt

    from app.bot.invoice_intent_processor import InvoiceIntentProcessor
    from app.db.session import SessionLocal
    from app.models import models

    phone = _num_phone()
    old, new = f"old{phone[1:]}@example.com", f"new{phone[1:]}@example.com"
    assert _signup_as(phone, old).status_code == 200
    assert _signup_as(phone, new).status_code == 200
    with SessionLocal() as db:
        stale = db.query(models.User).filter(models.User.email == old).one()
        stale.pending_phone_at = dt.datetime.now(dt.UTC) - dt.timedelta(days=3)
        db.commit()
        assert InvoiceIntentProcessor(db=db, client=MagicMock())._resolve_issuer_id(phone) == _user_by_email(new).id
    assert _user_by_email(new).phone == phone and _user_by_email(new).phone_verified
    assert _user_by_email(old).pending_phone is None


def test_phone_login_proves_a_sole_pending_claim():
    phone = _num_phone()
    email = f"l{phone[1:]}@example.com"
    assert _signup_as(phone, email).status_code == 200
    assert client.post("/auth/login/request", json={"phone": phone}).status_code == 200
    r = client.post("/auth/login/verify", json={"phone": phone, "otp": _otp(phone, "login")})
    assert r.status_code == 200, r.text
    user = _user_by_email(email)
    assert user.phone == phone and user.phone_verified and user.pending_phone is None


def test_whatsapp_only_auto_verifies_a_recently_saved_phone():
    import datetime as dt

    from app.bot.invoice_intent_processor import InvoiceIntentProcessor
    from app.db.session import SessionLocal
    from app.models import models
    from app.services.otp_service import remember_phone_claim

    phone = _num_phone()
    with SessionLocal() as db:
        user = models.User(
            name="Old", phone=phone, phone_verified=False,
            created_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=3),
        )
        db.add(user)
        db.commit()
        processor = InvoiceIntentProcessor(db=db, client=MagicMock())
        assert processor._resolve_issuer_id(phone) is None
        db.refresh(user)
        assert user.phone_verified is False

        remember_phone_claim(user.id, phone)
        assert processor._resolve_issuer_id(phone) == user.id
        db.refresh(user)
        assert user.phone_verified is True

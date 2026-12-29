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


def test_phone_change_requires_step_up_otp():
    phone = _num_phone()
    headers = {"Authorization": f"Bearer {_signup(phone)}"}
    new_phone = _num_phone()

    # Changing the phone without an OTP is rejected.
    r = client.post("/users/me/phone", json={"phone": new_phone}, headers=headers)
    assert r.status_code == 401, r.text

    # Request the step-up code (sent to the CURRENT phone), then retry with it.
    ro = client.post("/users/me/phone/request-otp", headers=headers)
    assert ro.status_code == 200, ro.text
    r2 = client.post(
        "/users/me/phone",
        json={"phone": new_phone, "otp": _otp(phone, "phone_change")},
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

    with SessionLocal() as db:
        db.query(models.User).filter(models.User.email == email).update({"phone_verified": True})
        db.commit()


def test_an_unverified_phone_is_released_to_whoever_signs_up_with_it():
    phone = _num_phone()
    squatter, owner = f"sq{phone[1:]}@example.com", f"own{phone[1:]}@example.com"
    assert _signup_as(phone, squatter).status_code == 200
    assert _user_by_email(squatter).phone == phone

    claimed = _signup_as(phone, owner)
    assert claimed is not None and claimed.status_code == 200, claimed.text
    assert _user_by_email(owner).phone == phone
    assert _user_by_email(squatter).phone is None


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


def test_linking_releases_an_unverified_phone_from_another_account():
    phone = _num_phone()
    squatter = f"sq{phone[1:]}@example.com"
    assert _signup_as(phone, squatter).status_code == 200

    me = f"me{phone[1:]}@example.com"
    from app.db.session import SessionLocal
    from app.models import models

    with SessionLocal() as db:  # an email-only account linking its first phone
        user = models.User(name="Me", email=me)
        db.add(user)
        db.commit()
        user_id = user.id
    from app.core.security import create_access_token

    headers = {"Authorization": f"Bearer {create_access_token(str(user_id), 60, 'free')}"}
    r = client.post("/users/me/phone", json={"phone": phone}, headers=headers)
    assert r.status_code == 200, r.text
    assert _user_by_email(squatter).phone is None
    assert _user_by_email(me).phone == phone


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

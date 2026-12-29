import json
import secrets

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.services.otp_service import InMemoryStore, OTPRateLimitError, OTPService


def _extract_otp(phone: str, purpose: str) -> str:
    service = OTPService()
    raw = service._store.get(f"otp:{purpose}:{phone}")  # type: ignore[attr-defined]
    assert raw is not None
    data = json.loads(raw)
    return data["code"]


def test_signup_requires_terms_acceptance():
    """Signup is rejected until the business accepts the Terms & Conditions."""
    client = TestClient(app)
    phone = "+234" + secrets.token_hex(4)
    resp = client.post(
        "/auth/signup/request",
        json={
            "phone": phone,
            "email": f"{phone.lstrip('+')}@example.com",
            "name": "NoTerms",
            "business_name": "No Terms Biz",
        },
    )
    assert resp.status_code == 400, resp.text
    assert "terms" in resp.text.lower()


def test_signup_and_login_with_otp():
    client = TestClient(app)
    phone = "+234" + secrets.token_hex(4)

    # Step 1: request signup OTP
    reg = client.post(
        "/auth/signup/request",
        json={
            "phone": phone,
            "email": f"{phone.lstrip('+')}@example.com",
            "name": "UserA",
            "business_name": "User A Biz",
            "accept_terms": True,
        },
    )
    assert reg.status_code == 200, reg.text

    otp = _extract_otp(phone, "signup")

    # Step 2: verify signup OTP and receive tokens
    verify_signup = client.post(
        "/auth/signup/verify",
        json={
            "phone": phone,
            "otp": otp,
            "bank_name": "Test Bank",
            "account_number": "0123456789",
            "account_name": "User A Biz",
        },
    )
    assert verify_signup.status_code == 200, verify_signup.text
    signup_payload = verify_signup.json()
    assert signup_payload["token_type"] == "bearer"
    refresh_cookie = verify_signup.cookies.get("whatsinvoice.refresh")
    assert refresh_cookie is not None

    # Step 3: request login OTP
    login_request = client.post("/auth/login/request", json={"phone": phone})
    assert login_request.status_code == 200, login_request.text

    login_otp = _extract_otp(phone, "login")

    # Step 4: verify login OTP and get tokens
    login_verify = client.post(
        "/auth/login/verify",
        json={"phone": phone, "otp": login_otp},
    )
    assert login_verify.status_code == 200, login_verify.text
    login_payload = login_verify.json()
    assert login_payload["token_type"] == "bearer"
    assert "access_expires_at" in login_payload


def test_signup_can_skip_bank_details():
    """Ad sign-ups can finish without bank details; the dashboard asks for them later."""
    client = TestClient(app)
    phone = "+234" + secrets.token_hex(4)
    reg = client.post(
        "/auth/signup/request",
        json={
            "phone": phone,
            "email": f"{phone.lstrip('+')}@example.com",
            "name": "NoBank",
            "business_name": "No Bank Biz",
            "accept_terms": True,
        },
    )
    assert reg.status_code == 200, reg.text
    otp = _extract_otp(phone, "signup")

    partial = client.post("/auth/signup/verify", json={"phone": phone, "otp": otp, "bank_name": "Test Bank"})
    assert partial.status_code == 422, partial.text

    verify = client.post("/auth/signup/verify", json={"phone": phone, "otp": otp})
    assert verify.status_code == 200, verify.text


class _NullDelivery:
    def send_otp_template(self, **kwargs):
        return ""


def test_otp_send_cap_per_identifier_is_429():
    svc = OTPService(store=InMemoryStore(), delivery=_NullDelivery())
    phone = "+2348000000001"
    for _ in range(OTPService.MAX_SENDS_PER_HOUR):
        svc.send_code(phone, purpose="login")
    with pytest.raises(OTPRateLimitError):
        svc.send_code(phone, purpose="login")


def test_otp_failed_verifications_persist_across_new_codes():
    store = InMemoryStore()
    svc = OTPService(store=store, delivery=_NullDelivery())
    phone = "+2348000000002"
    failures = 0
    while failures < OTPService.MAX_FAILED_VERIFICATIONS_PER_DAY:
        # A fresh code resets the per-code attempts but not the daily cap.
        store.delete(svc._send_count_key(phone))
        svc.send_code(phone, purpose="login")
        for _ in range(OTPService.MAX_ATTEMPTS):
            if failures >= OTPService.MAX_FAILED_VERIFICATIONS_PER_DAY:
                break
            assert svc.verify_otp(phone, "not-it", purpose="login") is False
            failures += 1
    store.delete(svc._send_count_key(phone))
    svc.send_code(phone, purpose="login")
    good = json.loads(store.get(f"otp:login:{phone}"))["code"]
    with pytest.raises(OTPRateLimitError):
        svc.verify_otp(phone, good, purpose="login")


def test_login_request_over_cap_returns_429():
    client = TestClient(app)
    phone = "+234" + secrets.token_hex(4)
    client.post(
        "/auth/signup/request",
        json={
            "phone": phone,
            "email": f"{phone.lstrip('+')}@example.com",
            "name": "Cap",
            "business_name": "Cap Biz",
            "accept_terms": True,
        },
    )
    otp = _extract_otp(phone, "signup")
    assert client.post("/auth/signup/verify", json={"phone": phone, "otp": otp}).status_code == 200
    statuses = [client.post("/auth/login/request", json={"phone": phone}).status_code for _ in range(5)]
    assert statuses[-1] == 429
    assert statuses.count(200) == OTPService.MAX_SENDS_PER_HOUR - 1


def test_refresh_rejected_for_deleted_user_and_admin_subjects(db_session):
    from app.core.security import create_refresh_token
    from app.models import models
    from app.services.auth_service import AuthService

    user = models.User(phone="+2348000000003", name="Gone")
    db_session.add(user)
    db_session.commit()
    token = create_refresh_token(str(user.id))
    svc = AuthService(db_session, OTPService(store=InMemoryStore(), delivery=_NullDelivery()))
    assert svc.refresh(token).user_id == user.id
    db_session.delete(user)
    db_session.commit()
    with pytest.raises(ValueError):
        svc.refresh(token)
    with pytest.raises(ValueError):
        svc.refresh(create_refresh_token("admin:1"))

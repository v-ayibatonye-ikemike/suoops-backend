"""Server-side signup conversions to Meta and TikTok (services.ad_conversions)."""

from __future__ import annotations

import hashlib
import itertools
import json

import httpx
import pytest
from pydantic import SecretStr

from app.models import models
from app.services import ad_conversions
from app.workers.tasks import ad_conversion_tasks

_n = itertools.count(1)


def _user(db, **kw):
    n = next(_n)
    kw.setdefault("name", "Ada Obi")
    kw.setdefault("email", f"Conv{n}@Example.com")
    kw.setdefault("business_name", f"Ada Glow {n}")
    kw.setdefault("pending_phone", "+2348012345678")
    user = models.User(**kw)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def configured(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "META_CAPI_ACCESS_TOKEN", SecretStr("meta-secret"))
    monkeypatch.setattr(settings, "TIKTOK_EVENTS_ACCESS_TOKEN", SecretStr("tt-secret"))
    monkeypatch.setattr(settings, "META_PIXEL_ID", "111")
    monkeypatch.setattr(settings, "TIKTOK_PIXEL_ID", "TTPIX")


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []

    def fake_post(url, json=None, headers=None, timeout=None):
        calls.append({"url": url, "json": json, "headers": headers or {}})
        body = {"code": 0} if "tiktok" in url else {"events_received": 1}
        return httpx.Response(200, json=body)

    monkeypatch.setattr(ad_conversions.httpx, "post", fake_post)
    return calls


CTX = {
    "fbp": "fb.1.1700000000000.123456789",
    "fbc": "fb.1.1700000000000.AbCdEf",
    "ttp": "abc_DEF-123",
    "ttclid": "E.C.P.xyz",
    "event_id": "8f2c1d3e-aaaa-4bbb-8ccc-123456789abc",
    "ip": "102.89.1.2",
    "user_agent": "Mozilla/5.0",
}


def test_sends_hashed_identifiers_only_and_shared_event_id(db_session, configured, sent):
    user = _user(db_session)
    result = ad_conversions.send_signup_conversions(user, CTX, now=1_700_000_000)

    assert result == {"meta": True, "tiktok": True}
    meta, tiktok = sent
    raw = json.dumps([meta["json"], tiktok["json"]])
    for secret in (user.email, user.email.lower(), "8012345678", "Ada", user.business_name):
        assert secret not in raw

    event = meta["json"]["data"][0]
    assert meta["url"].endswith("/111/events")
    assert event["event_name"] == "CompleteRegistration"
    assert event["event_id"] == "sign_up-8f2c1d3e-aaaa-4bbb-8ccc-123456789abc"
    assert event["user_data"]["em"] == [_sha(user.email.lower())]
    assert event["user_data"]["ph"] == [_sha("2348012345678")]
    assert event["user_data"]["fbc"] == CTX["fbc"]

    tt = tiktok["json"]
    assert tiktok["headers"] == {"Access-Token": "tt-secret"}
    assert "tt-secret" not in raw.replace(meta["json"].get("access_token", ""), "")
    assert tt["event_source_id"] == "TTPIX"
    assert tt["data"][0]["event_id"] == event["event_id"]
    assert tt["data"][0]["user"]["phone"] == _sha("+2348012345678")
    assert tt["data"][0]["user"]["ttclid"] == "E.C.P.xyz"


def test_off_until_tokens_are_set(db_session, sent):
    user = _user(db_session)
    assert ad_conversions.send_signup_conversions(user, CTX) == {"meta": None, "tiktok": None}
    assert sent == []


def test_context_drops_malformed_browser_values():
    ctx = ad_conversions.build_signup_context(
        {
            "fbp": "fb.1.1.2",
            "fbc": "<script>alert(1)</script>",
            "ttclid": "x" * 300,
            "ttp": 42,
            "signup_event_id": "bad id!",
            "_signup_ip": "1.2.3.4",
            "email": "never@copied.com",
        }
    )
    assert ctx["fbp"] == "fb.1.1.2"
    assert ctx["fbc"] is None and ctx["ttclid"] is None and ctx["ttp"] is None
    assert ctx["event_id"] is None
    assert "email" not in ctx
    assert ad_conversions.signup_event_id(7, ctx["event_id"]) == "sign_up-user-7"


def test_flagged_signups_are_not_reported(db_session, configured, sent):
    user = _user(db_session, flagged_for_review=True)
    assert ad_conversion_tasks.report_signup_conversion(user.id, CTX) == {"sent": False, "reason": "flagged"}
    assert sent == []


def test_rejection_is_logged_not_raised_and_outage_is_retryable(db_session, configured, monkeypatch):
    user = _user(db_session)
    monkeypatch.setattr(
        ad_conversions.httpx, "post", lambda url, **k: httpx.Response(200, json={"code": 40001, "message": "bad"})
        if "tiktok" in url else httpx.Response(400, json={"error": {"message": "bad token"}}),
    )
    assert ad_conversions.send_signup_conversions(user, CTX) == {"meta": False, "tiktok": False}

    monkeypatch.setattr(ad_conversions.httpx, "post", lambda url, **k: httpx.Response(503))
    with pytest.raises(ad_conversions.ConversionError):
        ad_conversions.send_signup_conversions(user, CTX)


def test_signup_schema_accepts_ad_ids():
    from app.models.schemas.auth import SignupStart

    payload = SignupStart(
        phone="+2348012345678", email="a@b.co", name="Ada", business_name="Ada Glow",
        fbc="fb.1.1.x", ttclid="abc", signup_event_id="8f2c1d3e-aaaa",
    )
    assert payload.model_dump()["fbc"] == "fb.1.1.x"

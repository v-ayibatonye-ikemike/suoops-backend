"""Hermetic verification contracts, consent, wallet accounting and API regressions."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.core.config import settings
from app.core.exceptions import InvalidCACError, InvalidTINError, LookupBalanceExhaustedError, ServiceUnavailableError
from app.db.base_class import Base
from app.db.session import get_db
from app.models.models import User
from app.models.tax_models import TaxProfile
from app.services import youverify_service as service
from app.services.tax_service import TaxProfileService
from app.utils.validators import normalize_tax_id

TIN = "1234567890123"
CAC = "RC1234567"
FEES = {"tin": 1200, "cac": 3400}  # Test prices, not provider pricing.


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as session:
        user = User(
            phone="+2348000000001", email="verification@example.test", name="Test Business", wallet_balance_kobo=100_000
        )
        session.add(user)
        session.flush()
        session.add(TaxProfile(user_id=user.id, tin=TIN))
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(settings, "YOUVERIFY_ENABLED", True)
    monkeypatch.setattr(settings, "YOUVERIFY_API_KEY", "fixture-key-not-a-secret")
    monkeypatch.setattr(settings, "YOUVERIFY_TIN_COST_KOBO", FEES["tin"])
    monkeypatch.setattr(settings, "YOUVERIFY_CAC_COST_KOBO", FEES["cac"])
    state = SimpleNamespace(
        status=200,
        error=None,
        requests=[],
        body={
            "success": True,
            "statusCode": 200,
            "data": {
                "id": "test-provider-reference",
                "status": "found",
                "name": "Acme Nigeria Ltd",
                "tin": TIN,
                "registrationNumber": CAC,
            },
        },
    )
    original = httpx.Client

    def handle(request):
        state.requests.append(request)
        if state.error:
            raise state.error
        if isinstance(state.body, str):
            return httpx.Response(state.status, text=state.body)
        return httpx.Response(state.status, json=state.body)

    monkeypatch.setattr(
        service.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs)
    )
    return state


def verify(db, kind="tin", **kwargs):
    user = db.query(User).one()
    options = {"consent": True, "expected_fee_kobo": FEES[kind], **kwargs}
    if kind == "tin":
        return service.verify_business_tin(db, user.id, TIN, **options)
    return service.verify_business_cac(db, user.id, CAC, **options)


@pytest.mark.parametrize("kind", ["tin", "cac"])
def test_documented_request_and_atomic_success(db, provider, kind, monkeypatch):
    audit = []
    monkeypatch.setattr(service, "log_audit_event", lambda *args, **kwargs: audit.append(kwargs))
    result = verify(db, kind)
    assert result.charged_kobo == FEES[kind]
    assert db.query(User).one().wallet_balance_kobo == 100_000 - FEES[kind]
    assert result.profile.tin_verified if kind == "tin" else result.profile.cac_verified
    if kind == "cac":
        assert result.profile.cac_registered_name == "Acme Nigeria Ltd"
        assert result.profile.rc_number == CAC
    request = provider.requests[0]
    assert request.headers["token"] == "fixture-key-not-a-secret"
    assert str(request.url) == service.YouverifyClient.BASE_URL + (
        "/v2/api/verifications/ng/tin" if kind == "tin" else "/v2/api/verifications/ng/company/basic"
    )
    assert json.loads(request.content) == (
        {"tin": TIN, "isSubjectConsent": True} if kind == "tin" else {"registrationNumber": CAC, "isConsent": True}
    )
    assert audit[0]["provider_reference"] == "test-provider-reference"
    assert audit[0]["consent_at"]
    assert TIN not in json.dumps(audit)


@pytest.mark.parametrize("kind", ["tin", "cac"])
def test_replay_has_zero_charge_and_no_provider_call(db, provider, kind):
    verify(db, kind)
    provider.status = 503
    result = verify(db, kind)
    assert result.charged_kobo == 0
    assert len(provider.requests) == 1
    assert db.query(User).one().wallet_balance_kobo == 100_000 - FEES[kind]


@pytest.mark.parametrize("kind", ["tin", "cac"])
def test_not_found_is_not_verification_and_does_not_charge(db, provider, kind):
    provider.body["data"]["status"] = "not_found"
    with pytest.raises(InvalidTINError if kind == "tin" else InvalidCACError):
        verify(db, kind)
    assert db.query(User).one().wallet_balance_kobo == 100_000
    profile = db.query(TaxProfile).one()
    assert not profile.tin_verified and not profile.cac_verified
    assert profile.verification_attempts == 1


@pytest.mark.parametrize("status", [400, 401, 402, 404, 429, 500, 503, 302])
def test_provider_http_errors_are_not_invalid_identifiers(db, provider, status):
    provider.status = status
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert db.query(User).one().wallet_balance_kobo == 100_000
    assert not db.query(TaxProfile).one().tin_verified


@pytest.mark.parametrize(
    "body",
    [
        "not-json",
        {},
        {"success": True, "statusCode": 200, "data": {}},
        {"success": False, "statusCode": 200, "data": {"id": "ref", "status": "found"}},
        {"success": True, "statusCode": 200, "data": {"id": "ref", "status": "pending"}},
        {
            "success": True,
            "statusCode": 200,
            "data": {"id": "ref", "status": "found", "name": "Acme", "tin": "9876543210123"},
        },
        {"success": True, "statusCode": 200, "data": {"id": "ref", "status": "found", "tin": TIN}},
    ],
)
def test_malformed_pending_and_mismatched_results_never_charge(db, provider, body):
    provider.body = body
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert db.query(User).one().wallet_balance_kobo == 100_000
    assert not db.query(TaxProfile).one().tin_verified


def test_timeout_has_no_automatic_retry_or_wallet_charge(db, provider):
    provider.error = httpx.ReadTimeout("fixture timeout")
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert len(provider.requests) == 1
    assert db.query(User).one().wallet_balance_kobo == 100_000


@pytest.mark.parametrize(
    "kwargs,error",
    [
        ({"consent": False}, ValueError),
        ({"expected_fee_kobo": 1}, ValueError),
    ],
)
def test_consent_and_quote_are_checked_before_provider(db, provider, kwargs, error):
    with pytest.raises(error):
        verify(db, **kwargs)
    assert not provider.requests
    assert db.query(User).one().wallet_balance_kobo == 100_000


def test_low_wallet_is_rejected_before_provider(db, provider):
    user = db.query(User).one()
    user.wallet_balance_kobo = 1
    db.commit()
    with pytest.raises(LookupBalanceExhaustedError):
        verify(db)
    assert not provider.requests
    assert user.wallet_balance_kobo == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("YOUVERIFY_ENABLED", False),
        ("YOUVERIFY_API_KEY", None),
        ("YOUVERIFY_TIN_COST_KOBO", None),
    ],
)
def test_unconfigured_checks_are_explicitly_unavailable(db, provider, monkeypatch, field, value):
    monkeypatch.setattr(settings, field, value)
    assert not service.verification_options()["tin"]["available"]
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert not provider.requests


def test_failed_commit_rolls_back_both_verification_and_wallet(db, provider, monkeypatch):
    original = db.commit
    monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(SQLAlchemyError("fixture commit failure")))
    with pytest.raises(SQLAlchemyError):
        verify(db)
    monkeypatch.setattr(db, "commit", original)
    assert db.query(User).one().wallet_balance_kobo == 100_000
    assert not db.query(TaxProfile).one().tin_verified
    result = verify(db)
    assert result.charged_kobo == FEES["tin"]
    assert db.query(User).one().wallet_balance_kobo == 100_000 - FEES["tin"]


def test_saved_identifier_change_rejects_stale_review(db, provider):
    db.query(TaxProfile).one().tin = "9876543210123"
    db.commit()
    with pytest.raises(ValueError, match="changed"):
        verify(db)
    assert not provider.requests


@pytest.mark.parametrize("value", [TIN, "9876543210", "12345678-0001"])
def test_current_and_legacy_tax_identifiers(value):
    assert normalize_tax_id(" " + value + " ") == value


@pytest.mark.parametrize("value", ["0000000000000", "123", "12345678901234", "abcdefghij"])
def test_invalid_tax_identifiers(value):
    with pytest.raises(ValueError):
        normalize_tax_id(value)


def test_saving_unchanged_tax_id_preserves_verification(db, provider):
    verify(db)
    user = db.query(User).one()
    result = TaxProfileService(db).update_profile(user.id, tin=TIN)
    assert result.tin_verified
    result = TaxProfileService(db).update_profile(user.id, tin="9876543210123")
    assert not result.tin_verified


@pytest.fixture
def api(db):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user_id] = lambda: db.query(User).one().id
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user_id, None)


def test_api_quotes_and_reports_actual_charge_on_replay(db, provider, api):
    options = api.get("/tax/profile/verification-options")
    assert options.status_code == 200
    assert options.json() == {
        "provider": "Youverify",
        "tin": {"available": True, "fee_kobo": FEES["tin"]},
        "cac": {"available": True, "fee_kobo": FEES["cac"]},
    }
    body = {"consent": True, "expected_fee_kobo": FEES["tin"], "tin": TIN}
    first = api.post("/tax/profile/verify-tin", json=body)
    assert first.status_code == 200, first.text
    assert first.json()["charged_kobo"] == FEES["tin"]
    second = api.post("/tax/profile/verify-tin", json=body)
    assert second.status_code == 200
    assert second.json()["charged_kobo"] == 0


def test_cac_api_stores_name_and_does_not_charge_a_replay(db, provider, api):
    body = {"consent": True, "expected_fee_kobo": FEES["cac"], "rc_number": CAC}
    first = api.post("/tax/profile/verify-cac", json=body)
    assert first.status_code == 200, first.text
    assert first.json()["registered_name"] == "Acme Nigeria Ltd"
    assert first.json()["charged_kobo"] == FEES["cac"]
    second = api.post("/tax/profile/verify-cac", json=body)
    assert second.status_code == 200
    assert second.json()["charged_kobo"] == 0
    assert len(provider.requests) == 1


@pytest.mark.parametrize("body", [{}, {"consent": False}, {"consent": True, "tin": TIN}])
def test_api_requires_consent_and_quote(db, provider, api, body):
    result = api.post("/tax/profile/verify-tin", json=body)
    assert result.status_code == 422
    assert not provider.requests

"""Registration-only provider, consent, wallet and API contracts."""

import copy
import json
from datetime import datetime, timedelta, timezone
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
from app.core.exceptions import InvalidCACError, LookupBalanceExhaustedError, ServiceUnavailableError
from app.db.base_class import Base
from app.db.session import get_db
from app.models.models import User
from app.models.tax_models import TaxProfile
from app.services import fastcac_service as service
from app.services.merchant_payment_policy import payout_fingerprint
from app.services.tax_service import TaxProfileService
from app.utils.validators import normalize_tax_id

TIN = "1234567890123"
CAC = "RC1234567"
FEE = 5000
BODY = {
    "object": "list",
    "data": [
        {
            "object": "cac_record",
            "number": "1234567",
            "type": "RC",
            "name": "Acme Nigeria Ltd",
            "status": "ACTIVE",
            "active": True,
        }
    ],
    "has_more": False,
    "amount_charged": "50.00",
    "transaction_id": "wtx_fixture_reference",
}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine, expire_on_commit=False)() as session:
        user = User(
            phone="+2348000000001", email="verification@example.test", name="Test Business",
            business_name=" ACME  nigeria Ltd ", wallet_balance_kobo=100_000,
        )
        session.add(user)
        session.flush()
        session.add(TaxProfile(user_id=user.id, tin=TIN))
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(settings, "FASTCAC_ENABLED", True)
    monkeypatch.setattr(settings, "FASTCAC_API_KEY", "fc_live_fixture_not_a_secret")
    monkeypatch.setattr(settings, "FASTCAC_CAC_COST_KOBO", FEE)
    state = SimpleNamespace(status=200, error=None, requests=[], body=copy.deepcopy(BODY))
    original = httpx.Client

    def handle(request):
        state.requests.append(request)
        if state.error:
            raise state.error
        if isinstance(state.body, str):
            return httpx.Response(state.status, text=state.body)
        return httpx.Response(state.status, json=state.body)

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["timeout"] == 20
        return original(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(service.httpx, "Client", client)
    return state


def verify(db, number=CAC, **kwargs):
    return service.verify_business_cac(
        db,
        db.query(User).one().id,
        number,
        **{"consent": True, "expected_fee_kobo": FEE, **kwargs},
    )


def assert_uncharged(db):
    assert db.query(User).one().wallet_balance_kobo == 100_000
    profile = db.query(TaxProfile).one()
    assert not profile.cac_verified
    assert not profile.tin_verified


def test_search_only_exact_match_and_atomic_charge(db, provider, monkeypatch):
    audit = []
    monkeypatch.setattr(service, "log_audit_event", lambda *args, **kwargs: audit.append(kwargs))
    result = verify(db)
    assert result.charged_kobo == FEE
    assert result.registry_status == "ACTIVE"
    assert result.profile.cac_verified and not result.profile.tin_verified
    assert not result.profile.vat_verified
    assert not result.profile.vat_registered
    assert result.profile.rc_number == CAC
    assert result.profile.cac_registered_name == "Acme Nigeria Ltd"
    assert db.query(User).one().wallet_balance_kobo == 95_000
    request = provider.requests[0]
    assert request.method == "GET"
    assert request.url.path == "/v1/businesses/search"
    assert dict(request.url.params) == {"query": CAC}
    assert request.headers["authorization"] == "Bearer fc_live_fixture_not_a_secret"
    assert not request.content
    assert audit[0]["provider"] == "fastcac"
    assert audit[0]["provider_reference"] == "wtx_fixture_reference"
    assert audit[0]["provider_cost_naira"] == "50.00"
    assert audit[0]["consent_at"]
    assert CAC not in json.dumps(audit) and TIN not in json.dumps(audit)


def test_does_not_trust_first_or_wrong_register_result(db, provider):
    wrong = {**provider.body["data"][0], "type": "BN", "name": "Wrong Business"}
    provider.body["data"].insert(0, wrong)
    assert verify(db).profile.cac_registered_name == "Acme Nigeria Ltd"


@pytest.mark.parametrize(
    "records", [[], [{**BODY["data"][0], "type": "BN"}], [{**BODY["data"][0], "number": "9999999"}]]
)
def test_no_exact_match_never_debits_merchant(db, provider, records):
    provider.body["data"] = records
    with pytest.raises(InvalidCACError):
        verify(db)
    assert_uncharged(db)
    assert db.query(TaxProfile).one().verification_attempts == 1


def test_record_presence_does_not_claim_active_status(db, provider):
    provider.body["data"][0].update(status="INACTIVE", active=False)
    result = verify(db)
    assert result.profile.cac_verified
    assert result.registry_status == "INACTIVE"
    assert service.registry_status_for_review(result.profile) == "inactive"
    assert verify(db, refresh_status=True).charged_kobo == 0
    assert len(provider.requests) == 1
    assert not result.profile.tin_verified


@pytest.mark.parametrize("age_days", [None, 29, 30])
def test_status_refresh_preserves_registration_and_charges_only_for_a_new_lookup(db, provider, age_days):
    profile = verify(db).profile
    user = db.query(User).one()
    before = payout_fingerprint(user)
    if age_days is None:
        profile.cac_registry_active = None
        profile.cac_status_checked_at = None
    else:
        profile.cac_status_checked_at = datetime.now(timezone.utc) - timedelta(days=age_days)
    db.commit()
    assert service.registry_status_for_review(profile) == {None: "missing", 29: "active", 30: "stale"}[age_days]
    assert verify(db).charged_kobo == 0
    result = verify(db, refresh_status=True)
    assert result.charged_kobo == (0 if age_days == 29 else FEE)
    assert len(provider.requests) == (1 if age_days == 29 else 2)
    assert service.registry_status_for_review(result.profile) == "active"
    assert payout_fingerprint(user) == before


@pytest.mark.parametrize("number", ["RC 1234567", "rc-1234567", " RC1234567 "])
def test_cac_input_normalization(db, provider, number):
    assert verify(db, number).profile.rc_number == CAC


@pytest.mark.parametrize("prefix", ["BN", "IT", "LP", "LLP"])
def test_supported_registers_are_matched_separately(db, provider, prefix):
    provider.body["data"][0]["type"] = prefix
    assert verify(db, prefix + "1234567").profile.rc_number == prefix + "1234567"


@pytest.mark.parametrize("number", ["1234567", "RC1", "XX1234567", "RC12-34567", "RC123456789012345678"])
def test_malformed_registration_rejected_before_provider(db, provider, number):
    with pytest.raises(ValueError):
        verify(db, number)
    assert not provider.requests
    assert_uncharged(db)


def test_confirmed_replay_has_no_call_or_charge_even_with_low_wallet(db, provider):
    verify(db)
    user = db.query(User).one()
    user.wallet_balance_kobo = 0
    db.commit()
    provider.status = 503
    result = verify(db)
    assert result.charged_kobo == 0
    assert len(provider.requests) == 1


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 429, 500, 503, 302])
def test_http_failures_are_unavailable_not_unregistered(db, provider, status):
    provider.status = status
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert_uncharged(db)


@pytest.mark.parametrize(
    "change",
    [
        "invalid_json",
        "missing_data",
        "reference",
        "name",
        "status",
        "ambiguous",
        "truncated",
        "invalid_type",
        "coerced_active",
    ],
)
def test_malformed_or_ambiguous_search_never_charges(db, provider, change):
    if change == "invalid_json":
        provider.body = "not-json"
    elif change == "missing_data":
        provider.body.pop("data")
    elif change == "reference":
        provider.body["transaction_id"] = " "
    elif change in ("name", "status"):
        provider.body["data"][0][change] = " "
    elif change == "ambiguous":
        provider.body["data"].append(copy.deepcopy(provider.body["data"][0]))
    elif change == "truncated":
        provider.body.update(data=[], has_more=True)
    elif change == "invalid_type":
        provider.body["data"][0]["type"] = "UNKNOWN"
    else:
        provider.body["data"][0]["active"] = "true"
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert_uncharged(db)


def test_timeout_never_retries_or_charges(db, provider):
    provider.error = httpx.ReadTimeout("fixture timeout")
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert len(provider.requests) == 1
    assert_uncharged(db)


@pytest.mark.parametrize("kwargs", [{"consent": False}, {"expected_fee_kobo": 1}])
def test_consent_and_price_checked_before_search(db, provider, kwargs):
    with pytest.raises(ValueError):
        verify(db, **kwargs)
    assert not provider.requests
    assert_uncharged(db)


def test_low_merchant_wallet_prevents_vendor_spend(db, provider):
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
        ("FASTCAC_ENABLED", False),
        ("FASTCAC_API_KEY", None),
        ("FASTCAC_API_KEY", "fc_test_fixture"),
        ("FASTCAC_API_KEY", "wrong-provider-key"),
    ],
)
def test_test_keys_and_unconfigured_checks_cannot_verify_live_profiles(db, provider, monkeypatch, field, value):
    monkeypatch.setattr(settings, field, value)
    assert not service.verification_options()["cac"]["available"]
    with pytest.raises(ServiceUnavailableError):
        verify(db)
    assert not provider.requests
    assert_uncharged(db)


def test_persistence_failure_rolls_back_wallet_and_verification(db, provider, monkeypatch):
    original = db.commit
    monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(SQLAlchemyError("fixture commit failure")))
    with pytest.raises(SQLAlchemyError):
        verify(db)
    monkeypatch.setattr(db, "commit", original)
    assert_uncharged(db)


@pytest.mark.parametrize("value", [TIN, "9876543210", "12345678-0001"])
def test_current_and_legacy_tax_id_storage(value):
    assert normalize_tax_id(" " + value + " ") == value


@pytest.mark.parametrize("value", ["0000000000000", "123", "12345678901234", "abcdefghij"])
def test_invalid_tax_id_storage(value):
    with pytest.raises(ValueError):
        normalize_tax_id(value)


def test_historical_tax_id_verification_is_preserved_until_identifier_changes(db):
    profile = db.query(TaxProfile).one()
    profile.tin_verified = True
    db.commit()
    user = db.query(User).one()
    assert TaxProfileService(db).update_profile(user.id, tin=TIN).tin_verified
    assert not TaxProfileService(db).update_profile(user.id, tin="9876543210123").tin_verified


@pytest.fixture
def api(db):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user_id] = lambda: db.query(User).one().id
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user_id, None)


def test_api_quote_cac_result_and_zero_charge_replay(db, provider, api):
    assert api.get("/tax/profile/verification-options").json() == {
        "provider": "FastCAC",
        "tin": {"available": False, "fee_kobo": None},
        "cac": {"available": True, "fee_kobo": FEE},
    }
    body = {"consent": True, "expected_fee_kobo": FEE, "rc_number": CAC}
    first = api.post("/tax/profile/verify-cac", json=body)
    assert first.status_code == 200, first.text
    assert first.json()["registered_name"] == "Acme Nigeria Ltd"
    assert first.json()["registry_status"] == "ACTIVE"
    assert first.json()["charged_kobo"] == FEE
    replay = api.post("/tax/profile/verify-cac", json=body)
    assert replay.status_code == 200
    assert replay.json()["charged_kobo"] == 0
    assert len(provider.requests) == 1


@pytest.mark.parametrize("path", ["/tax/profile/verify-cac", "/merchant-verification/cac"])
def test_wrong_company_rejected_before_wallet_charge(db, provider, api, path):
    provider.body["data"][0]["name"] = "Acme Nigeria"
    response = api.post(path, json={"consent": True, "expected_fee_kobo": FEE, "rc_number": CAC})
    assert response.status_code == 409, response.text
    assert "business name" in response.text
    assert len(provider.requests) == 1
    assert_uncharged(db)
    assert db.query(TaxProfile).one().rc_number is None


@pytest.mark.parametrize("name", [None, "   "])
def test_missing_business_name_stops_before_lookup(db, provider, name):
    db.query(User).one().business_name = name
    db.commit()
    with pytest.raises(service.BusinessNameMismatch):
        verify(db)
    assert not provider.requests
    assert_uncharged(db)


def test_saved_mismatch_not_verified_or_recharged(db, provider, api):
    verify(db)
    user = db.query(User).one()
    user.business_name = "Other Limited"
    db.commit()
    with pytest.raises(service.BusinessNameMismatch):
        verify(db)
    assert len(provider.requests) == 1
    assert user.wallet_balance_kobo == 100_000 - FEE
    assert not TaxProfileService(db).get_tax_summary(user.id)["registration"]["cac_verified"]
    status = api.get("/merchant-verification").json()
    assert status["cac_mismatch"] and not status["business_verified"] and not status["eligible"]
    user.business_name = "Acme Nigeria Ltd"
    db.commit()
    assert verify(db).charged_kobo == 0
    assert len(provider.requests) == 1


def test_legacy_tin_endpoint_explicitly_unavailable_without_spend(db, provider, api):
    result = api.post("/tax/profile/verify-tin", json={"consent": True, "expected_fee_kobo": FEE, "tin": TIN})
    assert result.status_code == 503
    assert not provider.requests
    assert_uncharged(db)


@pytest.mark.parametrize("body", [{}, {"consent": False}, {"consent": True, "rc_number": CAC}])
def test_api_requires_consent_and_fee(db, provider, api, body):
    assert api.post("/tax/profile/verify-cac", json=body).status_code == 422
    assert not provider.requests

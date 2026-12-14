import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.routes_admin_auth import get_current_admin
from app.api.routes_merchant_verification import ReviewSetup, review, router
from app.core.config import settings
from app.core.csrf import CSRFMiddleware
from app.core.security import create_access_token
from app.services.merchant_payment_policy import payout_fingerprint
from app.services.merchant_verification import apply_snapshot, verification_status
from app.services.ninja_identity import NinjaIdentityClient, VerificationError
from tests import test_merchant_verification as verification_cases
from tests.test_merchant_verification import begin, snapshot


def test_missing_environment_requires_matching_live_listing(db_session, merchant, flow):
    from app.services import merchant_verification as service

    attempt = begin(db_session, merchant)
    detail = snapshot(attempt, outcome="review").model_dump(exclude={"sandbox"})
    with patch.object(NinjaIdentityClient, "_request", side_effect=[detail, [detail]]) as request:
        result = NinjaIdentityClient().snapshot(attempt.provider_id)
        assert request.call_args.kwargs["params"] == {
            "sandbox": "false", "customer_ref": attempt.reference, "limit": 100,
        }
    for _ in range(2):
        service.apply_snapshot(db_session, attempt.id, result, flow)
    status = service.verification_status(db_session, merchant.user)
    assert status["provider_review"] and not status["identity_on_file"]
    assert status["charged_kobo"] == 30000 and status["reserved_kobo"] == 0
    assert status["tier"] == "basic" and not status["verification_url"]


@pytest.mark.parametrize("change", [
    {"sandbox": True}, {"sandbox": "false"}, {"sandbox": None}, {"id": "vs_other"},
    {"flow_id": "different"}, {"customer_ref": "other"}, "duplicate", "missing",
])
def test_unconfirmed_live_listing_is_blocked(db_session, merchant, change):
    attempt = begin(db_session, merchant)
    detail = snapshot(attempt).model_dump(exclude={"sandbox"})
    rows = [detail, detail] if change == "duplicate" else [] if change == "missing" else [{**detail, **change}]
    with patch.object(NinjaIdentityClient, "_request", side_effect=[detail, rows]), pytest.raises(VerificationError):
        NinjaIdentityClient().snapshot(attempt.provider_id)
    assert attempt.fee_reserved_kobo == 30000

flow = verification_cases.flow
merchant = verification_cases.merchant


def event(attempt, **data):
    return {
        "event": "verification.completed", "event_id": "evt_fixture",
        "data": {
            "verification_id": attempt.provider_id, "flow_id": attempt.flow_id,
            "sandbox": False, "status": "completed", "outcome": "verified",
            **data,
        },
    }


def headers(raw):
    return {"Content-Type": "application/json", "x-ninja-signature": "hmac-sha256=" + hmac.new(
        settings.NINJA_WEBHOOK_SECRET.encode(), raw, hashlib.sha256,
    ).hexdigest()}


def test_status_is_authenticated_and_does_not_infer_approval_from_cac(client, db_session, merchant):
    assert client.get("/merchant-verification").status_code == 401
    auth = {"Authorization": "Bearer " + create_access_token(str(merchant.user.id))}
    result = client.get("/merchant-verification", headers=auth)
    assert result.status_code == 200
    assert result.json()["business_verified"]
    assert result.json()["tier"] == "basic"
    assert result.json()["order_limit_naira"] == 200000
    assert result.json()["held_limit_naira"] == 500000
    assert not result.json()["eligible"]
    assert result.json()["identity_fee_kobo"] == 30000
    assert result.json()["reserved_kobo"] == 0
    assert result.json()["verification_url"] is None


@pytest.mark.asyncio
async def test_requires_ownership_structure_evidence_for_company(db_session, merchant):
    attempt = begin(db_session, merchant)
    proof = ReviewSetup(
        approve=True, business_authority_confirmed=True,
        evidence_reference="SUPPORT-TICKET-1234",
    )
    with pytest.raises(HTTPException, match="beneficial owners"):
        await review(attempt.id, proof, db_session, merchant.admin)


@pytest.mark.asyncio
@pytest.mark.parametrize("linked_account_changed", [False, True])
async def test_review_uses_provider_bank_check_instead_of_manual_checkbox(
    db_session, merchant, flow, linked_account_changed,
):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    proof = ReviewSetup(
        approve=True, business_authority_confirmed=True,
        ownership_structure_confirmed=True, evidence_reference="SUPPORT-TICKET-1234",
    )
    with (
        patch("app.services.merchant_verification.refresh_verification", return_value=attempt) as refresh,
        patch(
            "app.services.merchant_verification.verify_payout_bank",
            return_value="changed" if linked_account_changed else payout_fingerprint(merchant.user),
        ) as bank,
    ):
        if linked_account_changed:
            with pytest.raises(VerificationError, match="updated bank details"):
                await review(attempt.id, proof, db_session, merchant.admin)
            assert attempt.status == "review"
        else:
            result = await review(attempt.id, proof, db_session, merchant.admin)
            assert result["status"] == "approved"
        refresh.assert_called_once_with(db_session, merchant.user.id)
        bank.assert_awaited_once()


def test_review_queue_exposes_provider_evidence_summary(client, db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    client.app.dependency_overrides[get_current_admin] = lambda: merchant.admin
    try:
        response = client.get("/admin/merchant-verifications")
    finally:
        client.app.dependency_overrides.pop(get_current_admin)
    assert response.status_code == 200
    row, = response.json()["items"]
    assert row["identity_verified_at"] and row["identity_expires_at"] and row["cac_checked_at"]
    assert row["cac_registry_status"] == "active" and row["cac_status_checked_at"]
    assert not row["bank_changed"] and not row["sole_proprietor_evidence_required"]
    assert "account_number" not in row


@pytest.mark.parametrize("registry_active,days_old", [(None, 0), (False, 0), (True, 30)])
def test_company_approval_requires_fresh_active_fastcac(db_session, merchant, flow, registry_active, days_old):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    profile = merchant.user.tax_profile
    profile.cac_registry_active = registry_active
    profile.cac_status_checked_at = datetime.now(timezone.utc) - timedelta(days=days_old)
    db_session.commit()
    with pytest.raises(VerificationError, match="fresh FastCAC result"):
        verification_cases.review_verification(
            db_session, attempt.id, admin_id=merchant.admin.id,
            approve=True, evidence_reference="SUPPORT-TICKET-1234",
        )
    assert attempt.status == "review"


@pytest.mark.parametrize("signature", [None, "hmac-sha256=wrong"])
def test_callback_rejects_missing_or_invalid_signature(client, merchant, signature):
    with patch("app.api.routes_merchant_verification.NinjaIdentityClient") as gateway:
        result = client.post("/webhooks/ninja", json={}, headers={"x-ninja-signature": signature} if signature else {})
    assert result.status_code == 401
    gateway.assert_not_called()


@pytest.mark.parametrize("sandbox", [True, "false", 0])
def test_signed_sandbox_or_non_boolean_flag_is_rejected(client, db_session, merchant, sandbox):
    attempt = begin(db_session, merchant)
    raw = json.dumps(event(attempt, sandbox=sandbox)).encode()
    with patch("app.api.routes_merchant_verification.NinjaIdentityClient") as gateway:
        result = client.post("/webhooks/ninja", content=raw, headers=headers(raw))
    assert result.status_code == 400
    gateway.assert_not_called()
    assert attempt.fee_reserved_kobo == 30000


def test_forged_completed_outcome_cannot_replace_authoritative_biometrics(client, db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    raw = json.dumps(event(attempt, face_score=100, liveness_score=100)).encode()
    with patch("app.api.routes_merchant_verification.NinjaIdentityClient") as gateway:
        gateway.return_value.snapshot.return_value = snapshot(
            attempt, status="id_submitted", completed_at=None, face_score=None, liveness_score=None,
        )
        gateway.return_value.validate_flow.return_value = flow
        result = client.post("/webhooks/ninja", content=raw, headers=headers(raw))
    assert result.status_code == 200, result.text
    db_session.refresh(attempt)
    assert attempt.identity_verified_at is None
    assert not verification_status(db_session, merchant.user)["eligible"]
    assert attempt.fee_charged_kobo == 30000


def test_callback_body_is_bounded(client, merchant):
    assert client.post("/webhooks/ninja", content=b"x" * 65537).status_code == 413


def test_merchant_mutations_remain_csrf_protected_but_signed_callback_is_exempt(merchant):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(CSRFMiddleware, enabled=True)
    client = TestClient(app)
    for path in ["/merchant-verification/start", "/merchant-verification/cac",
                 "/merchant-verification/refresh", "/merchant-verification/cancel"]:
        assert client.post(path, json={}).status_code == 403
    assert client.post("/webhooks/ninja", json={}).status_code == 401


def test_platform_staff_permission_is_distinct_from_merchant_administrator(client, merchant):
    auth = {"Authorization": "Bearer " + create_access_token(str(merchant.user.id))}
    assert client.get("/admin/merchant-verifications", headers=auth).status_code in {401, 403}
    client.app.dependency_overrides[get_current_admin] = lambda: SimpleNamespace(
        id=merchant.admin.id, is_super_admin=False,
    )
    try:
        assert client.get("/admin/merchant-verifications").status_code == 403
        assert client.patch("/admin/merchant-verifications/1", json={
            "approve": True, "evidence_reference": "SUPPORT-TICKET-1234",
        }).status_code == 403
        assert client.post("/admin/merchant-verifications/1/release-reservation", json={
            "provider_no_charge_confirmed": True, "evidence_reference": "PROVIDER-NO-CHARGE-1234",
        }).status_code == 403
    finally:
        client.app.dependency_overrides.pop(get_current_admin)


@pytest.mark.parametrize("id_type", ["nin", "bvn"])
def test_live_flow_contract_and_no_redirects(merchant, flow, id_type):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=[{**flow.model_dump(), "id_types": [id_type]}])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    with patch("app.services.ninja_identity.httpx.Client", return_value=client):
        assert NinjaIdentityClient().validate_flow(flow.id).id == flow.id
    assert len(requests) == 1
    assert requests[0].url.host == "api.ninja.boucloud.io"
    assert requests[0].headers["Authorization"] == "Bearer sk_fixture"

    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"Location": "https://untrusted.example"}),
    ))
    with patch("app.services.ninja_identity.httpx.Client", return_value=client):
        with pytest.raises(VerificationError):
            NinjaIdentityClient().validate_flow(flow.id)


@pytest.mark.parametrize("changes", [
    {"sandbox": True}, {"selfie_required": False}, {"liveness_required": False},
    {"global_aml": True}, {"local_aml": True}, {"selfie_threshold": 84}, {"liveness_threshold": 89},
    {"id_types": ["nin", "bvn"]}, {"id_types": ["passport"]},
])
def test_modified_or_billable_addon_flow_is_rejected_before_reserving(db_session, merchant, flow, changes):
    with patch.object(NinjaIdentityClient, "_request", return_value=[{**flow.model_dump(), **changes}]):
        with pytest.raises(VerificationError):
            NinjaIdentityClient().validate_flow(flow.id)
    assert merchant.user.wallet_balance_kobo == 100000


@pytest.mark.parametrize("url,sandbox", [
    ("https://untrusted.example/kyc/?t=fixture", False),
    ("https://www.ninja.ng@untrusted.example/kyc/?t=fixture", False),
    ("http://www.ninja.ng/kyc/?t=fixture", False),
    ("https://www.ninja.ng/kyc/?t=fixture", True),
])
def test_untrusted_or_sandbox_hosted_link_is_not_returned(merchant, url, sandbox):
    link = merchant.gateway.create_link.return_value.model_dump()
    with patch.object(NinjaIdentityClient, "_request", return_value={**link, "url": url, "sandbox": sandbox}):
        with pytest.raises(VerificationError):
            NinjaIdentityClient().create_link(merchant.reference, "Owner", "Person")

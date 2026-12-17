from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest

from app.core.config import settings
from app.models.admin_models import AdminUser
from app.models.models import MerchantVerification, User
from app.models.tax_models import TaxProfile
from app.services.merchant_payment_policy import (
    merchant_cards_available,
    merchant_collection_provider,
    merchant_tier,
    merchant_verified,
    payout_fingerprint,
)
from app.services.merchant_verification import (
    apply_snapshot,
    cancel_verification,
    release_unconfirmed_reservation,
    review_verification,
    start_verification,
    verify_payout_bank,
)
from app.services.ninja_identity import HostedLink, IdentityFlow, IdentitySnapshot, VerificationError
from tests.test_invoice_payment_service import _seed


@pytest.fixture
def flow():
    return IdentityFlow.model_validate({
        "id": "vf_fixture1", "status": "active", "sandbox": False, "id_types": ["bvn"],
        "rules": {
            "min_age": 18, "accept_score": 0.9,
            "fields": [
                {"field": name, "match": "exact_ci", "source": "business", "required": True}
                for name in ("first_name", "last_name")
            ],
        },
        "selfie_required": True, "liveness_required": True,
        "selfie_threshold": 85, "liveness_threshold": 90, "global_aml": False, "local_aml": False,
    })


@pytest.fixture
def merchant(db_session, monkeypatch, flow):
    for key, value in {
        "NINJA_ENABLED": True, "NINJA_API_KEY": "sk_fixture", "NINJA_FLOW_ID": flow.id,
        "NINJA_WEBHOOK_SECRET": "fixture-signing-value-at-least-thirty-two-characters",
        "NINJA_IDENTITY_FEE_KOBO": 30000,
        "ESCROW_COLLECTOR_PROVIDER": "flutterwave",
        "FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED": True,
        "ESCROW_HOLD_BANK_TRANSFER_ONLY": False,
    }.items():
        monkeypatch.setattr(settings, key, value)
    user, invoice = _seed(db_session)
    user.name = "Owner Person"
    user.business_name = "Owner Biz"
    user.wallet_balance_kobo = 100000
    user.account_name = "OWNER BIZ"
    profile = TaxProfile(
        user_id=user.id, rc_number="RC1234567", cac_verified=True,
        cac_registered_name="OWNER BIZ", cac_verified_at=datetime.now(timezone.utc),
        cac_registry_active=True, cac_status_checked_at=datetime.now(timezone.utc),
    )
    db_session.add(profile)
    admin = AdminUser(name="Reviewer", email="reviewer@example.test", hashed_password="fixture", is_super_admin=True)
    db_session.add(admin)
    db_session.commit()
    gateway = Mock()
    gateway.validate_flow.return_value = flow
    gateway.create_link.return_value = HostedLink(
        id="vs_fixture1", url="https://www.ninja.ng/kyc/?t=fixture",
        sandbox=False, expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
    )
    return SimpleNamespace(user=user, invoice=invoice, admin=admin, gateway=gateway, reference=str(uuid4()))


def begin(db, merchant):
    return start_verification(
        db, merchant.user.id, first_name="Owner", last_name="Person", reference=merchant.reference,
        consent=True, expected_fee_kobo=30000,
        verified_payout_fingerprint=payout_fingerprint(merchant.user), client=merchant.gateway,
    )


def test_new_identity_check_rejects_nin_flow_before_reserving(db_session, merchant, flow):
    merchant.gateway.validate_flow.return_value = flow.model_copy(update={"id_types": ["nin"]})
    with pytest.raises(VerificationError, match="must require BVN") as exc:
        begin(db_session, merchant)
    assert exc.value.status_code == 503
    assert merchant.user.wallet_balance_kobo == 100000
    merchant.gateway.create_link.assert_not_called()


def snapshot(attempt, **changes):
    return IdentitySnapshot.model_validate({
        "id": attempt.provider_id, "flow_id": attempt.flow_id, "customer_ref": attempt.reference,
        "sandbox": False, "status": "completed", "outcome": "verified",
        "completed_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
        "consent_at": None,
        "face_score": 96, "liveness_score": 99,
        "fields": [
            {"field": name, "match": "exact", "score": 1}
            for name in ("first_name", "last_name")
        ],
        **changes,
    })


def approve(db, merchant, attempt):
    return review_verification(
        db, attempt.id, admin_id=merchant.admin.id, approve=True, evidence_reference="SUPPORT-TICKET-1234",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("profile", "account", "accepted"), [
    ("Owner Person", "OWNER MIDDLE PERSON", True),
    ("Owner Middle Person", "OWNER MIDDLE PERSON", True),
    ("Owner Person", "Other Middle Person", False),
    ("Owner Person", "Owner Middle Other", False),
    ("Owner Person", "Owner Person Limited", False),
    ("Owner Person", "Owner And Person", False),
    ("Owner Person", "Owner & Person", False),
    ("Owner Middle Person", "Owner Different Person", False),
    ("Owner Person", "Owner A B Person", False),
])
async def test_personal_bank_middle_name(db_session, merchant, profile, account, accepted):
    user = merchant.user
    user.tax_profile.cac_verified = False
    user.name = profile
    user.account_name = account
    with patch("app.services.paystack_subaccount_service.PaystackSubaccountService") as service:
        service.return_value.resolve_bank_code = AsyncMock(return_value="999")
        service.return_value.resolve_account = AsyncMock(return_value=account)
        if accepted:
            assert await verify_payout_bank(db_session, user, "Owner Person") == payout_fingerprint(user)
            service.return_value.resolve_account = AsyncMock(return_value="Owner Different Person")
        with pytest.raises(VerificationError, match="must belong"):
            await verify_payout_bank(db_session, user, "Owner Person")


@pytest.mark.asyncio
async def test_personal_kyc_requires_own_bank_and_never_approves_a_business(db_session, merchant, flow, monkeypatch):
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "paystack")
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", "flutterwave")
    user = merchant.user
    user.tax_profile.cac_verified = False
    user.tax_profile.rc_number = None
    user.account_name = "Owner Person"
    db_session.commit()
    with patch("app.services.paystack_subaccount_service.PaystackSubaccountService") as service:
        service.return_value.resolve_bank_code = AsyncMock(return_value="999")
        service.return_value.resolve_account = AsyncMock(return_value="Someone Else")
        with pytest.raises(VerificationError, match="must belong"):
            await verify_payout_bank(db_session, user, "Owner Person")
        service.return_value.resolve_account = AsyncMock(return_value="OWNER PERSON")
        assert await verify_payout_bank(db_session, user, "Owner Person") == payout_fingerprint(user)
    attempt = begin(db_session, merchant)
    assert not attempt.business_rc
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    assert merchant_tier(user) == "basic"
    approve(db_session, merchant, attempt)
    db_session.expire(user, ["merchant_verifications"])
    assert merchant_tier(user) == "identity"
    assert merchant_collection_provider(user) == "paystack"
    assert not merchant_verified(user)
    assert not merchant_cards_available(user)
    user.account_number = "1234500000"
    assert merchant_tier(user) == "basic"


def test_registration_alone_never_enables_cards(merchant):
    assert merchant.user.tax_profile.cac_verified
    assert not merchant_verified(merchant.user)
    assert not merchant_cards_available(merchant.user)


@pytest.mark.parametrize("default,trusted", [("paystack", "flutterwave"), ("flutterwave", "paystack")])
def test_collection_route_follows_business_approval(db_session, merchant, flow, monkeypatch, default, trusted):
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", default)
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", trusted)
    assert merchant_collection_provider(merchant.user) == default
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    assert merchant_collection_provider(merchant.user) == default
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])
    assert merchant_collection_provider(merchant.user) == trusted
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", default)
    assert merchant_collection_provider(merchant.user) == default


@pytest.mark.parametrize("revocation", ["flag", "bank", "business", "expiry"])
def test_revocation_removes_trusted_route(db_session, merchant, flow, monkeypatch, revocation):
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "paystack")
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", "flutterwave")
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])
    assert merchant_collection_provider(merchant.user) == "flutterwave"
    if revocation == "flag":
        merchant.user.flagged_for_review = True
    elif revocation == "bank":
        merchant.user.account_number = "9876543210"
    elif revocation == "business":
        merchant.user.business_name = "Different Business"
    else:
        attempt.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert merchant_collection_provider(merchant.user) == "paystack"
    assert not merchant_cards_available(merchant.user)


@pytest.mark.parametrize("trusted", ["flutterwave", "paystack"])
@pytest.mark.parametrize("approved", [True, False])
def test_public_card_options_follow_selected_rail(
    client, db_session, merchant, flow, monkeypatch, trusted, approved,
):
    default = "paystack" if trusted == "flutterwave" else "flutterwave"
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", default)
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", trusted)
    monkeypatch.setattr(settings, "ESCROW_ENABLED", True)
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, f"{trusted.upper()}_INTERNATIONAL_PAYMENTS_APPROVED", approved)
    monkeypatch.setattr(settings, f"{default.upper()}_INTERNATIONAL_PAYMENTS_APPROVED", not approved)
    merchant.user.storefront_slug = "routed-cards"
    merchant.user.storefront_enabled = True
    merchant.user.store_status = "active"
    merchant.invoice.channel = "storefront"
    db_session.commit()
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    for url in ("/public/store/routed-cards", f"/public/invoices/{merchant.invoice.invoice_id}"):
        response = client.get(url)
        assert response.status_code == 200, response.text
        assert response.json()["international_cards_available"] is approved


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", ["flutterwave", "paystack"])
async def test_trusted_checkout_and_historical_rail_survive_switch(
    client, db_session, merchant, flow, monkeypatch, trusted,
):
    from app.models import models
    from app.models.payment_models import PaymentTransaction
    from app.services.collections.flutterwave import FlutterwaveCollectionProvider
    from app.services.collections.paystack import PaystackCollectionProvider
    from app.services.escrow_service import _collector_for_charge, refund_escrow
    from app.services.invoice_payment_service import start_invoice_payment

    default = "paystack" if trusted == "flutterwave" else "flutterwave"
    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", default)
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", trusted)
    monkeypatch.setattr(settings, "ESCROW_ENABLED", True)
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, f"{trusted.upper()}_INTERNATIONAL_PAYMENTS_APPROVED", True)
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    merchant.user.paystack_subaccount_active = False
    merchant.user.paystack_subaccount_code = None
    merchant.user.online_payments_opt_in = True
    merchant.user.online_terms_v1_at = datetime.now(timezone.utc)
    db_session.commit()
    cls = FlutterwaveCollectionProvider if trusted == "flutterwave" else PaystackCollectionProvider
    other_cls = PaystackCollectionProvider if trusted == "flutterwave" else FlutterwaveCollectionProvider
    with (
        patch.object(
            cls, "initialize_hold_charge", return_value=Mock(authorization_url="https://checkout.test")
        ) as init,
        patch.object(other_cls, "initialize_hold_charge") as other,
    ):
        result = await start_invoice_payment(db_session, merchant.invoice, merchant.user)
    other.assert_not_called()
    assert init.call_args.kwargs["metadata"]["cards_allowed"] is True
    transaction = db_session.query(PaymentTransaction).filter_by(reference=result["reference"]).one()
    assert transaction.provider.value == trusted
    assert transaction.payment_metadata["collector"] == trusted
    assert transaction.payment_metadata["requires_provider_settlement"] is True
    assert transaction.payment_metadata["merchant_tier"] == "business"
    escrow = db_session.query(models.StorefrontOrderEscrow).filter_by(invoice_id=merchant.invoice.id).one()
    assert escrow.fee_kobo == 0
    assert escrow.payout_kobo == int(merchant.invoice.amount * 100)

    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", default)
    merchant.user.flagged_for_review = True
    db_session.commit()
    assert _collector_for_charge(db_session, result["reference"]) == trusted
    handler = f"app.api.routes_webhooks._handle_{trusted}_invoice_payment"
    with patch(handler, return_value={"status": "ok"}) as verify:
        response = client.post(
            f"/public/invoices/{merchant.invoice.invoice_id}/verify",
            params={"reference": result["reference"]},
        )
    assert response.status_code == 200, response.text
    verify.assert_called_once()
    escrow.charge_reference = result["reference"]
    escrow.status = "held"
    db_session.commit()
    with patch.object(cls, "refund", return_value={"status": "success"}) as refund:
        assert refund_escrow(db_session, escrow)
    assert refund.call_args.kwargs["reference"] == result["reference"]


@pytest.mark.asyncio
async def test_checkout_rechecks_routing_under_seller_lock(db_session, merchant, flow, monkeypatch):
    from app.services.escrow_service import lock_collection_seller
    from app.services.invoice_payment_service import PaymentInitError, start_invoice_payment

    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "paystack")
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "ESCROW_ENABLED", True)
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])

    def revoke(db, seller_id):
        seller = lock_collection_seller(db, seller_id)
        seller.flagged_for_review = True
        db.flush()
        return seller

    monkeypatch.setattr("app.services.escrow_service.lock_collection_seller", revoke)
    with patch("app.services.collections.get_collection_provider_named") as provider:
        with pytest.raises(PaymentInitError, match="eligibility changed"):
            await start_invoice_payment(db_session, merchant.invoice, merchant.user)
    provider.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["secret", "gateway", "velocity"])
async def test_routing_failures_never_retry_on_other_rail(db_session, merchant, flow, monkeypatch, failure):
    from app.models.payment_models import PaymentStatus, PaymentTransaction
    from app.services.collections import CollectionError
    from app.services.collections.flutterwave import FlutterwaveCollectionProvider
    from app.services.collections.paystack import PaystackCollectionProvider
    from app.services.invoice_payment_service import PaymentInitError, start_invoice_payment

    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", "paystack")
    monkeypatch.setattr(settings, "ESCROW_TRUSTED_COLLECTOR_PROVIDER", "flutterwave")
    monkeypatch.setattr(settings, "ESCROW_ENABLED", True)
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", None if failure == "secret" else "fixture-not-a-secret")
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])
    if failure == "velocity":
        monkeypatch.setattr("app.services.escrow_service.seller_velocity_hold_reason", lambda *args: "velocity")
    with (
        patch.object(
            FlutterwaveCollectionProvider, "initialize_hold_charge", side_effect=CollectionError("timeout"),
        ) as flutterwave,
        patch.object(PaystackCollectionProvider, "initialize_hold_charge") as paystack,
    ):
        with pytest.raises(PaymentInitError) as error:
            await start_invoice_payment(db_session, merchant.invoice, merchant.user)
    paystack.assert_not_called()
    if failure == "gateway":
        flutterwave.assert_called_once()
        assert error.value.status_code == 502
        assert db_session.query(PaymentTransaction).one().status == PaymentStatus.FAILED
    else:
        flutterwave.assert_not_called()
        assert error.value.status_code == (503 if failure == "secret" else 409)
        assert db_session.query(PaymentTransaction).count() == 0
    if failure == "velocity":
        db_session.refresh(merchant.user)
        assert merchant.user.flagged_for_review


@pytest.mark.parametrize("provider", ["stripe", "", "Flutterwave"])
def test_invalid_trusted_provider_is_rejected(provider):
    from pydantic import ValidationError

    from app.core.config import BaseAppSettings

    with pytest.raises(ValidationError, match="ESCROW_TRUSTED_COLLECTOR_PROVIDER"):
        BaseAppSettings.model_validate({**settings.model_dump(), "ESCROW_TRUSTED_COLLECTOR_PROVIDER": provider})


def test_start_reserves_once_and_replays_same_link(db_session, merchant):
    first = begin(db_session, merchant)
    second = begin(db_session, merchant)
    assert first.id == second.id
    assert first.status == "pending"
    assert first.fee_reserved_kobo == 30000
    assert first.fee_charged_kobo == 0
    assert merchant.user.wallet_balance_kobo == 70000
    merchant.gateway.create_link.assert_called_once()


def test_unavailable_provider_does_not_debit(db_session, merchant, monkeypatch):
    monkeypatch.setattr(settings, "NINJA_ENABLED", False)
    with pytest.raises(VerificationError, match="No charge"):
        begin(db_session, merchant)
    assert merchant.user.wallet_balance_kobo == 100000
    assert db_session.query(MerchantVerification).count() == 0
    merchant.gateway.create_link.assert_not_called()


def test_wrong_fee_does_not_debit(db_session, merchant, monkeypatch):
    monkeypatch.setattr(settings, "NINJA_IDENTITY_FEE_KOBO", 40000)
    with pytest.raises(VerificationError, match="fee changed"):
        begin(db_session, merchant)
    assert merchant.user.wallet_balance_kobo == 100000


def test_uncertain_link_never_retries_or_reserves_twice(db_session, merchant):
    merchant.gateway.create_link.side_effect = VerificationError("Provider timed out")
    with pytest.raises(VerificationError, match="timed out"):
        begin(db_session, merchant)
    attempt = db_session.query(MerchantVerification).one()
    assert attempt.status == "initializing"
    assert attempt.fee_reserved_kobo == 30000
    assert begin(db_session, merchant).id == attempt.id
    merchant.gateway.create_link.assert_called_once()
    assert merchant.user.wallet_balance_kobo == 70000


def test_verified_registry_without_biometrics_is_not_identity_approval(db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(
        attempt, status="id_submitted", completed_at=None, face_score=None, liveness_score=None,
    ), flow)
    assert attempt.identity_verified_at is None
    assert attempt.fee_charged_kobo == 30000
    assert not merchant_verified(merchant.user)
    with pytest.raises(VerificationError, match="Completed live identity"):
        approve(db_session, merchant, attempt)


@pytest.mark.parametrize("changes", [
    {"face_score": None}, {"liveness_score": None}, {"face_score": 84.9},
    {"liveness_score": 89.9}, {"fields": []}, {"outcome": "review"},
])
def test_incomplete_or_weak_proofs_cannot_be_approved(db_session, merchant, flow, changes):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt, **changes), flow)
    with pytest.raises(VerificationError):
        approve(db_session, merchant, attempt)
    assert not merchant_verified(merchant.user)


def test_owner_before_bank_can_reuse_identity_once(db_session, merchant, flow):
    from app.services import merchant_verification as service

    user = merchant.user
    bank = user.bank_name, user.account_number, user.account_name
    user.bank_name = user.account_number = user.account_name = None
    db_session.commit()
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    expiry = attempt.expires_at
    state = service.verification_status(db_session, user)
    assert state["identity_on_file"] and state["business_payout_pending"] and not state["bank_linked"]
    user.bank_name, user.account_number, user.account_name = bank
    db_session.commit()
    assert service.can_resubmit_business(user, attempt)
    fingerprint = payout_fingerprint(user)
    service.submit_business_review(db_session, user.id, attempt.reference, fingerprint)
    assert attempt.status == "review" and service.utc(attempt.expires_at) == service.utc(expiry)
    assert user.wallet_balance_kobo == 70000
    with pytest.raises(service.VerificationError):
        service.submit_business_review(db_session, user.id, attempt.reference, fingerprint)


def test_complete_identity_still_requires_business_review(db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    proof = snapshot(attempt)
    apply_snapshot(db_session, attempt.id, proof, flow)
    apply_snapshot(db_session, attempt.id, proof, flow)
    assert attempt.status == "review"
    assert attempt.fee_charged_kobo == 30000
    assert attempt.fee_reserved_kobo == 0
    assert merchant.user.wallet_balance_kobo == 70000
    assert not merchant_verified(merchant.user)
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])
    assert merchant_verified(merchant.user)
    assert merchant_cards_available(merchant.user)


@pytest.mark.parametrize("changes", [{"sandbox": True}, {"customer_ref": "another-merchant"}, {"flow_id": "vf_wrong"}])
def test_foreign_or_sandbox_result_cannot_consume_reservation(db_session, merchant, flow, changes):
    attempt = begin(db_session, merchant)
    with pytest.raises(VerificationError, match="does not belong"):
        apply_snapshot(db_session, attempt.id, snapshot(attempt, **changes), flow)
    assert attempt.fee_charged_kobo == 0
    assert attempt.fee_reserved_kobo == 30000


@pytest.mark.parametrize("field,value", [
    ("name", "Another Person"), ("name", "Owner"), ("business_name", "Other Biz"), ("business_name", ""),
])
def test_profile_mismatch_before_reservation(db_session, merchant, field, value):
    setattr(merchant.user, field, value)
    db_session.commit()
    with pytest.raises(VerificationError, match="profile"):
        begin(db_session, merchant)
    merchant.gateway.create_link.assert_not_called()
    assert merchant.user.wallet_balance_kobo == 100000


def test_registration_change_blocks_review(db_session, merchant, flow):
    merchant.user.name = "  OWNER   Person "
    db_session.commit()
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    merchant.user.name = "Other Person"
    db_session.commit()
    with pytest.raises(VerificationError, match="unchanged"):
        approve(db_session, merchant, attempt)
    assert not merchant_verified(merchant.user)


@pytest.mark.parametrize("attribute,value", [
    ("name", "Another Person"),
    ("account_number", "9876543210"), ("account_name", "ANOTHER OWNER"), ("business_name", "Another Business"),
    ("flagged_for_review", True),
])
def test_account_or_business_change_revokes_card_capability(db_session, merchant, flow, attribute, value):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])
    assert merchant_verified(merchant.user)
    setattr(merchant.user, attribute, value)
    assert not merchant_verified(merchant.user)
    assert not merchant_cards_available(merchant.user)


def test_personal_badge_never_grants_business_access(client, db_session, merchant, flow):
    owner = merchant.user
    owner.tax_profile.cac_verified = False
    owner.tax_profile.rc_number = None
    owner.account_name = "Owner Middle Person"
    owner.storefront_slug = "personal-check"
    owner.storefront_enabled = True
    owner.store_status = "active"
    db_session.commit()
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    urls = ["/public/store/personal-check", f"/public/invoices/{merchant.invoice.invoice_id}"]
    for url in urls:
        data = client.get(url).json()
        assert data["merchant_tier"] == "identity"
        assert data["merchant_verified"] is False
        assert data["international_cards_available"] is False
    owner.flagged_for_review = True
    db_session.commit()
    for url in urls:
        assert client.get(url).json()["merchant_tier"] == "basic"


def test_storefront_badge_follows_profile_approval(client, db_session, merchant, flow):
    merchant.user.storefront_slug = "profile-check"
    merchant.user.storefront_enabled = True
    merchant.user.store_status = "active"
    db_session.commit()
    url = "/public/store/profile-check"
    invoice_url = f"/public/invoices/{merchant.invoice.invoice_id}"
    assert client.get(invoice_url).json()["merchant_verified"] is False
    assert client.get(url).json()["merchant_verified"] is False
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    assert client.get(url).json()["merchant_verified"] is True
    assert client.get(invoice_url).json()["merchant_verified"] is True
    assert client.get(invoice_url).json()["merchant_tier"] == "business"
    merchant.user.name = "Another Person"
    db_session.commit()
    result = client.get(url)
    assert result.status_code == 200
    assert result.json()["merchant_verified"] is False
    assert result.json()["merchant_tier"] == "basic"
    assert result.json()["international_cards_available"] is False
    assert client.get(invoice_url).json()["merchant_verified"] is False


def test_cancelling_unused_link_releases_reservation_once(db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    proof = snapshot(
        attempt, status="cancelled", outcome=None, fields=[], face_score=None, liveness_score=None,
    )
    merchant.gateway.snapshot.return_value = proof
    cancel_verification(db_session, merchant.user.id, merchant.gateway)
    apply_snapshot(db_session, attempt.id, proof, flow)
    assert merchant.user.wallet_balance_kobo == 100000
    assert attempt.fee_reserved_kobo == 0
    assert attempt.fee_charged_kobo == 0
    assert attempt.status == "cancelled"


def test_no_match_is_billed_once_and_never_approved(db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    proof = snapshot(attempt, status="failed", outcome="not_found", fields=[], face_score=None, liveness_score=None)
    apply_snapshot(db_session, attempt.id, proof, flow)
    apply_snapshot(db_session, attempt.id, proof, flow)
    assert attempt.status == "rejected"
    assert attempt.fee_charged_kobo == 30000
    assert merchant.user.wallet_balance_kobo == 70000
    assert not merchant_verified(merchant.user)


def test_stale_callback_cannot_undo_approved_proof(db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    proof = snapshot(attempt)
    apply_snapshot(db_session, attempt.id, proof, flow)
    approve(db_session, merchant, attempt)
    old = snapshot(
        attempt, status="id_submitted", completed_at=None, face_score=None, liveness_score=None,
        updated_at=proof.updated_at - timedelta(seconds=1),
    )
    apply_snapshot(db_session, attempt.id, old, flow)
    assert attempt.status == "approved"
    assert attempt.fee_charged_kobo == 30000


@pytest.mark.asyncio
async def test_bank_resolver_failure_has_no_success_fallback(db_session, merchant):
    from app.services.paystack_subaccount_service import SubaccountError

    with patch("app.services.paystack_subaccount_service.PaystackSubaccountService") as service:
        service.return_value.resolve_bank_code = AsyncMock(side_effect=SubaccountError("Unavailable"))
        with pytest.raises(VerificationError, match="could not be confirmed"):
            await verify_payout_bank(db_session, merchant.user, "Owner Person")
    assert merchant.user.wallet_balance_kobo == 100000


@pytest.mark.asyncio
async def test_bank_must_match_registered_business(db_session, merchant):
    with patch("app.services.paystack_subaccount_service.PaystackSubaccountService") as service:
        service.return_value.resolve_bank_code = AsyncMock(return_value="999")
        service.return_value.resolve_account = AsyncMock(return_value="ANOTHER PERSON")
        with pytest.raises(VerificationError, match="must belong"):
            await verify_payout_bank(db_session, merchant.user, "Owner Person")
    assert merchant.user.wallet_balance_kobo == 100000


def test_invalid_reference_is_a_domain_error_without_reservation(db_session, merchant):
    merchant.reference = "not-a-uuid"
    with pytest.raises(VerificationError, match="valid verification request"):
        begin(db_session, merchant)
    assert merchant.user.wallet_balance_kobo == 100000


def test_duplicate_reference_from_another_owner_is_rejected_without_debit(db_session, merchant):
    attempt = begin(db_session, merchant)
    other = User(name="Other Merchant", phone="+2348011119988")
    db_session.add(other)
    db_session.flush()
    attempt.reference = str(uuid4())
    attempt.user_id = other.id
    merchant.reference = attempt.reference
    db_session.commit()
    with pytest.raises(VerificationError, match="already used"):
        begin(db_session, merchant)
    assert merchant.user.wallet_balance_kobo == 70000
    assert merchant.gateway.create_link.call_count == 1


def test_approved_merchant_does_not_accidentally_pay_again(db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])
    merchant.reference = str(uuid4())
    assert begin(db_session, merchant).id == attempt.id
    assert merchant.user.wallet_balance_kobo == 70000
    merchant.gateway.create_link.assert_called_once()


def test_rejected_staff_decision_survives_provider_refresh(db_session, merchant, flow):
    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    review_verification(
        db_session, attempt.id, admin_id=merchant.admin.id, approve=False, evidence_reference="SUPPORT-REJECTION-1234",
    )
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    assert attempt.status == "rejected"
    assert not merchant_verified(merchant.user)


@pytest.mark.parametrize("consent_at", ["missing", "present"])
def test_ambiguous_cancel_does_not_refund_reserved_fee(db_session, merchant, flow, consent_at):
    attempt = begin(db_session, merchant)
    proof = snapshot(
        attempt, status="cancelled", outcome=None, fields=[], face_score=None, liveness_score=None,
        consent_at=datetime.now(timezone.utc) if consent_at == "present" else None,
    )
    if consent_at == "missing":
        proof = IdentitySnapshot.model_validate(proof.model_dump(exclude={"consent_at"}))
    apply_snapshot(db_session, attempt.id, proof, flow)
    assert attempt.fee_reserved_kobo == 30000
    assert merchant.user.wallet_balance_kobo == 70000


def test_staff_no_charge_reconciliation_releases_once_without_approval(db_session, merchant):
    merchant.gateway.create_link.side_effect = VerificationError("Provider timed out")
    with pytest.raises(VerificationError):
        begin(db_session, merchant)
    attempt = db_session.query(MerchantVerification).one()
    attempt.created_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()
    for _ in range(2):
        release_unconfirmed_reservation(
            db_session, attempt.id, admin_id=merchant.admin.id, evidence_reference="NINJA-NO-SESSION-CONFIRMATION",
        )
    assert attempt.status == "rejected"
    assert attempt.fee_reserved_kobo == 0
    assert merchant.user.wallet_balance_kobo == 100000
    assert not merchant_verified(merchant.user)


def test_staff_cannot_release_an_active_or_charged_link(db_session, merchant):
    attempt = begin(db_session, merchant)
    with pytest.raises(VerificationError, match="unbilled"):
        release_unconfirmed_reservation(
            db_session, attempt.id, admin_id=merchant.admin.id, evidence_reference="NINJA-NO-SESSION-CONFIRMATION",
        )
    assert merchant.user.wallet_balance_kobo == 70000


@pytest.mark.parametrize("bank_only,provider_approved,expected", [
    (False, True, True), (True, True, False), (False, False, False),
])
def test_verified_merchant_still_obeys_provider_controls(
    db_session, merchant, flow, monkeypatch, bank_only, provider_approved, expected,
):
    from app.api.routes_invoice_public import _public_invoice_payload

    attempt = begin(db_session, merchant)
    apply_snapshot(db_session, attempt.id, snapshot(attempt), flow)
    approve(db_session, merchant, attempt)
    db_session.expire(merchant.user, ["merchant_verifications"])
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "fixture-not-a-secret")
    monkeypatch.setattr(settings, "ESCROW_HOLD_BANK_TRANSFER_ONLY", bank_only)
    monkeypatch.setattr(settings, "FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED", provider_approved)
    assert _public_invoice_payload(merchant.invoice, merchant.user)["international_cards_available"] is expected


@pytest.mark.parametrize("meta,expected", [
    ({"collector": "flutterwave", "requires_merchant_verification": True,
      "requires_provider_settlement": True, "provider_settlement_confirmed": True}, False),
    ({"collector": "flutterwave", "requires_merchant_verification": True,
      "requires_provider_settlement": False}, True),
    ({"collector": "paystack", "requires_merchant_verification": False}, True),
    ({"requires_provider_settlement": False}, True),
])
def test_new_card_payouts_recheck_identity_without_blocking_local_or_historical_payouts(merchant, meta, expected):
    from app.services.escrow_service import _provider_settlement_cleared

    db = Mock()
    transaction = SimpleNamespace(payment_metadata=meta)
    db.query.return_value.filter_by.return_value.one_or_none.side_effect = [transaction, merchant.user]
    escrow = SimpleNamespace(id=1, charge_reference="fixture", seller_id=merchant.user.id)
    assert _provider_settlement_cleared(db, escrow) is expected


@pytest.mark.parametrize("channel,required,expected", [
    ("bank_transfer", True, False), ("card", True, True), ("bank_transfer", None, None),
])
def test_only_authoritative_paystack_bank_transfer_bypasses_new_identity_gate(
    db_session, merchant, channel, required, expected,
):
    from app.api.routes_webhooks import _handle_paystack_invoice_payment
    from app.models.payment_models import PaymentTransaction
    from app.services.collections.base import ChargeStatus

    meta = {"invoice_id": merchant.invoice.invoice_id, "collector": "paystack"}
    if required is not None:
        meta["requires_merchant_verification"] = required
        meta["requires_provider_settlement"] = required
    transaction = PaymentTransaction(
        user_id=merchant.user.id, reference="INVPAY-MERCHANT-FIXTURE", amount=1100000,
        currency="NGN", payment_metadata=meta, plan_before=merchant.user.plan, plan_after=merchant.user.plan,
        customer_email="merchant@example.test",
    )
    db_session.add(transaction)
    db_session.commit()
    with (
        patch("app.services.collections.get_collection_provider_named") as provider,
        patch("app.api.routes_webhooks._record_webhook", return_value=False),
        patch("app.api.routes_webhooks._finalize_invoice_payment", return_value={"status": "ok"}),
    ):
        provider.return_value.verify_charge.return_value = ChargeStatus(
            status="successful", amount_kobo=1100000, currency="NGN", provider_tx_id="17",
            raw={"data": {"channel": channel, "reference": transaction.reference}},
        )
        _handle_paystack_invoice_payment({
            "event": "charge.success", "data": {"reference": transaction.reference},
        }, db_session, None)
    assert transaction.payment_metadata.get("requires_merchant_verification") is expected
    assert transaction.payment_metadata.get("requires_provider_settlement") is expected
    if required:
        assert transaction.payment_metadata["provider_transaction_id"] == "17"

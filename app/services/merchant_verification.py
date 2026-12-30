"""Paid identity attempts, reviewed business authority and fail-closed eligibility."""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.audit import log_audit_event
from app.core.config import settings
from app.core.encryption import decrypt_value, encrypt_value
from app.models.integrity_models import adjust, debited_promo_kobo
from app.models.models import MerchantVerification, User
from app.services.fastcac_service import registry_status_for_review, verification_options
from app.services.merchant_payment_policy import (
    business_matches,
    business_payout_pending,
    merchant_tier,
    payout_fingerprint,
    profile_name,
    utc,
)
from app.services.ninja_identity import (
    IdentityFlow,
    IdentitySnapshot,
    NinjaIdentityClient,
    VerificationError,
    configured,
)

logger = logging.getLogger(__name__)
_TERMINAL = {"approved", "rejected", "cancelled", "expired"}


def _private(value: str) -> str:
    encrypted = encrypt_value(value)
    if not encrypted or (settings.ENV.lower() in {"prod", "production"} and encrypted == value):
        raise VerificationError("Secure identity storage is not configured.", 503)
    return encrypted


def latest_attempt(db: Session, user_id: int) -> MerchantVerification | None:
    return (
        db.query(MerchantVerification).filter_by(user_id=user_id)
        .order_by(MerchantVerification.id.desc()).first()
    )


def _bank_words(value: str | None) -> list[str]:
    aliases = {"LIMITED": "LTD", "COMPANY": "CO"}
    return [aliases.get(word, word) for word in re.findall(r"[A-Z0-9]+", (value or "").upper())]


def bank_requirement(user: User) -> str:
    profile = user.tax_profile
    if not profile or not profile.cac_verified:
        return "personal"
    if re.fullmatch(r"BN[0-9]{2,17}", (profile.rc_number or "").upper()):
        return "business_or_sole_proprietor"
    return "corporate"


def _identity_current(attempt: MerchantVerification | None) -> bool:
    return bool(
        attempt and attempt.status in {"review", "approved"}
        and attempt.identity_verified_at and attempt.provider_id
        and attempt.provider_status == "completed" and attempt.provider_outcome == "verified"
        and attempt.expires_at and utc(attempt.expires_at) > datetime.now(timezone.utc)
        and attempt.fee_charged_kobo and not attempt.fee_reserved_kobo
    )


def can_resubmit_business(user: User, attempt: MerchantVerification | None) -> bool:
    if not attempt or not _identity_current(attempt) or not business_matches(user) or user.flagged_for_review:
        return False
    if attempt.business_rc and attempt.business_rc != user.tax_profile.rc_number:
        return False
    if attempt.business_rc and attempt.payout_fingerprint == payout_fingerprint(user):
        return False
    names = json.loads(decrypt_value(attempt.encrypted_name) or "[]")
    return len(names) == 2 and _owner_matches(user, " ".join(names))


def verification_status(db: Session, user: User) -> dict:
    from app.services.escrow_service import collection_limits, remaining_collection_kobo

    attempt = latest_attempt(db, user.id)
    profile = user.tax_profile
    tier = merchant_tier(user)
    matched = business_matches(user)
    order_limit, held_limit = collection_limits(db, user)
    requirement = bank_requirement(user)
    bank_linked = bool(user.bank_name and user.account_number and user.account_name)
    return {
        "tier": tier,
        "provider_status": attempt.provider_status if attempt else None,
        "provider_review": bool(attempt and attempt.status == "review" and attempt.provider_outcome == "review"),
        "last_provider_update": attempt.provider_updated_at if attempt else None,
        "payout_frozen_until": user.payout_frozen_until,
        "identity_on_file": _identity_current(attempt),
        "business_payout_pending": business_payout_pending(user),
        "bank_requirement": requirement,
        "bank_linked": bank_linked,
        "business_bank_matches": bool(
            matched and bank_linked and profile and _bank_words(user.account_name)
            and _bank_words(user.account_name) == _bank_words(profile.cac_registered_name)
        ),
        "can_resubmit_business": can_resubmit_business(user, attempt),
        "identity_expired": bool(attempt and attempt.identity_verified_at and attempt.expires_at
                                 and utc(attempt.expires_at) <= datetime.now(timezone.utc)),
        "order_limit_naira": order_limit,
        "held_limit_naira": held_limit,
        "remaining_collection_kobo": (
            remaining_collection_kobo(db, user, held_limit) if held_limit is not None else None
        ),
        "available": configured(),
        "cac_available": verification_options()["cac"]["available"],
        "business_verified": matched,
        "business_matches": matched,
        "cac_mismatch": bool(profile and profile.cac_verified and not matched),
        "profile_name": user.name,
        "profile_business": user.business_name,
        "registered_name": profile.cac_registered_name if profile and profile.cac_verified else None,
        "registered_rc": profile.rc_number if matched else None,
        "cac_registry_status": registry_status_for_review(profile) if matched else "missing",
        "cac_fee_kobo": settings.FASTCAC_CAC_COST_KOBO,
        "identity_fee_kobo": settings.NINJA_IDENTITY_FEE_KOBO,
        "status": attempt.status if attempt else "not_started",
        "reference": attempt.reference if attempt else None,
        "eligible": tier == "business",
        "crypto_available": False,
        "reserved_kobo": attempt.fee_reserved_kobo if attempt else 0,
        "charged_kobo": attempt.fee_charged_kobo if attempt else 0,
        "verification_url": (
            decrypt_value(attempt.encrypted_url)
            if attempt and attempt.status == "pending" and not attempt.fee_charged_kobo and attempt.encrypted_url
            and attempt.expires_at and utc(attempt.expires_at) > datetime.now(timezone.utc)
            else None
        ),
        "message": (
            "Identity checks require provider activation before any fee is reserved."
            if not configured() else
            "The identity fee is reserved upfront and applies once you submit your ID, including a no-match. "
            "Unused cancelled links release the reservation. Business authority and payout ownership are reviewed "
            "before card access; crypto needs separate provider approval."
        ),
    }


def _has_one_middle_name(short: str, full: str) -> bool:
    names = profile_name(short).split()
    parts = profile_name(full).split()
    return (
        len(names) == 2 and len(parts) == 3
        and names == [parts[0], parts[2]]
        and all(part.isalpha() for part in parts)
        and parts[1] not in {"and", "or", "ltd", "limited", "company", "co", "plc"}
    )


def _owner_matches(user: User, legal_name: str) -> bool:
    return bool(profile_name(user.name)) and (
        profile_name(user.name) == profile_name(legal_name) or _has_one_middle_name(legal_name, user.name)
    )


def _require_profile_match(user: User, legal_name: str) -> None:
    if user.tax_profile and user.tax_profile.cac_verified and not business_matches(user):
        raise VerificationError("Your profile business name must match the registered CAC name.", 409)
    if not _owner_matches(user, legal_name):
        raise VerificationError("Your legal first and last names must match your registration profile.", 409)


def start_verification(
    db: Session, user_id: int, *, first_name: str, last_name: str,
    reference: str, consent: bool, expected_fee_kobo: int,
    verified_payout_fingerprint: str,
    client: NinjaIdentityClient | None = None,
) -> MerchantVerification:
    if consent is not True:
        raise VerificationError("Consent and authority to represent this business are required.", 400)
    if not configured():
        raise VerificationError("Identity verification is awaiting provider activation. No charge was made.", 503)
    if expected_fee_kobo != settings.NINJA_IDENTITY_FEE_KOBO:
        raise VerificationError("The fee changed. Refresh and review the current quote.", 409)
    names = [first_name.strip(), last_name.strip()]
    if any(not name or len(name) > 100 or any(ord(char) < 32 for char in name) for name in names):
        raise VerificationError("Enter your legal first and last names.", 400)
    try:
        reference = str(uuid.UUID(reference))
    except ValueError as exc:
        raise VerificationError("A valid verification request reference is required.", 400) from exc
    gateway = client or NinjaIdentityClient()
    flow = gateway.validate_flow(settings.NINJA_FLOW_ID or "")
    if flow.id_types != ["bvn"]:
        raise VerificationError("The live identity flow must require BVN for new checks.", 503)
    user = db.query(User).filter_by(id=user_id).populate_existing().with_for_update().one()
    collision = db.query(MerchantVerification).filter_by(reference=reference).one_or_none()
    if collision and collision.user_id != user_id:
        db.rollback()
        raise VerificationError("That request reference is already used. Start a new verification request.", 409)
    previous = latest_attempt(db, user_id)
    if previous and previous.reference == reference:
        db.rollback()
        return previous
    if previous and merchant_tier(user) != "basic":
        db.rollback()
        return previous
    if can_resubmit_business(user, previous):
        raise VerificationError("Submit your current identity for business review instead of paying again.", 409)
    expired_review = bool(
        previous and previous.status == "review" and previous.identity_verified_at
        and previous.expires_at and utc(previous.expires_at) <= datetime.now(timezone.utc)
    )
    if previous and ((previous.status not in _TERMINAL and not expired_review) or previous.fee_reserved_kobo):
        db.rollback()
        raise VerificationError("Refresh or finish your existing verification before starting another.", 409)
    profile = user.tax_profile
    _require_profile_match(user, " ".join(names))
    if not business_matches(user) and not (user.bank_name and user.account_number and user.account_name):
        db.rollback()
        raise VerificationError("Save your business payout account before verification.", 409)
    if verified_payout_fingerprint != payout_fingerprint(user):
        db.rollback()
        raise VerificationError("Your business or payout account changed. Verify the current details again.", 409)
    fee = settings.NINJA_IDENTITY_FEE_KOBO
    if int(user.wallet_balance_kobo or 0) < fee:
        db.rollback()
        raise VerificationError("Top up your wallet to cover the quoted identity fee.", 402)
    attempt = MerchantVerification(
        user_id=user_id, reference=reference, status="initializing",
        flow_id=settings.NINJA_FLOW_ID,
        encrypted_name=_private(json.dumps(names)),
        # An empty registration marks a personal check, never a business approval.
        business_rc=profile.rc_number if profile and profile.cac_verified else "",
        business_name=profile.cac_registered_name if profile and profile.cac_verified else "",
        payout_fingerprint=payout_fingerprint(user),
        fee_reserved_kobo=fee,
        fee_charged_kobo=0,
    )
    adjust(user, -fee, "identity_check_hold", reference=reference)
    db.add(attempt)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if db.query(MerchantVerification).filter_by(reference=reference).first():
            raise VerificationError(
                "That request reference is already used. Refresh verification status.", 409,
            ) from exc
        raise
    # Keep an uncertain request durable. Retrying must reconcile this reference,
    # not mint another billable link or debit the merchant again.
    link = gateway.create_link(reference, *names)
    db.query(User).filter_by(id=user_id).populate_existing().with_for_update().one()
    attempt = db.query(MerchantVerification).filter_by(id=attempt.id).populate_existing().with_for_update().one()
    if attempt.status != "initializing" or attempt.fee_reserved_kobo != fee:
        db.rollback()
        raise VerificationError("The reservation changed during link creation. Contact support before proceeding.", 409)
    attempt.provider_id = link.id
    attempt.encrypted_url = _private(link.url)
    attempt.expires_at = link.expires_at
    attempt.status = "pending"
    db.commit()
    log_audit_event("merchant.identity_started", user_id=user_id, reference=reference, reserved_kobo=fee)
    return attempt


def apply_snapshot(
    db: Session, attempt_id: int, snapshot: IdentitySnapshot, flow: IdentityFlow,
) -> MerchantVerification:
    existing = db.get(MerchantVerification, attempt_id)
    if existing is None:
        raise VerificationError("Identity verification was not found.", 404)
    user = db.query(User).filter_by(id=existing.user_id).populate_existing().with_for_update().one()
    attempt = db.query(MerchantVerification).filter_by(id=attempt_id).populate_existing().with_for_update().one()
    if (
        snapshot.sandbox or snapshot.id != attempt.provider_id or snapshot.flow_id != attempt.flow_id
        or snapshot.customer_ref != attempt.reference or flow.id != attempt.flow_id
    ):
        db.rollback()
        raise VerificationError("The provider result does not belong to this live merchant verification.", 409)
    flow.require_live_biometrics()
    if attempt.provider_updated_at and utc(snapshot.updated_at) < utc(attempt.provider_updated_at):
        db.rollback()
        logger.info("Ignored older merchant identity result attempt_id=%s", attempt_id)
        return attempt
    if attempt.status == "rejected" and attempt.reviewed_by is not None and attempt.fee_charged_kobo:
        return attempt
    if snapshot.submitted and not attempt.fee_reserved_kobo and not attempt.fee_charged_kobo:
        attempt.status = "rejected" if attempt.reviewed_by is not None else "review"
        attempt.identity_verified_at = None
        attempt.provider_status = snapshot.status
        attempt.provider_outcome = snapshot.outcome
        attempt.provider_updated_at = snapshot.updated_at
        db.commit()
        logger.error("Identity submission reported after reservation release attempt_id=%s", attempt.id)
        raise VerificationError(
            "The provider reported submission after an unused-link refund. Support must reconcile this result.", 409,
        )
    if snapshot.submitted and attempt.fee_reserved_kobo:
        attempt.fee_charged_kobo += attempt.fee_reserved_kobo
        attempt.fee_reserved_kobo = 0
    terminal_unused = bool(
        snapshot.status in {"cancelled", "expired"} and not snapshot.submitted
        and "consent_at" in snapshot.model_fields_set and snapshot.consent_at is None
    )
    if terminal_unused and attempt.fee_reserved_kobo:
        adjust(
            user, attempt.fee_reserved_kobo, "identity_check_release", reference=attempt.reference,
            promo=debited_promo_kobo(db, ("identity_check_hold",), attempt.reference),
        )
        attempt.fee_reserved_kobo = 0
    attempt.provider_status = snapshot.status
    attempt.provider_outcome = snapshot.outcome
    attempt.provider_updated_at = snapshot.updated_at
    fields = {field.field: field for field in snapshot.fields}
    complete = bool(
        snapshot.status == "completed" and snapshot.completed_at and snapshot.outcome == "verified"
        and snapshot.face_score is not None and snapshot.face_score >= flow.selfie_threshold
        and snapshot.liveness_score is not None and snapshot.liveness_score >= flow.liveness_threshold
        and all(
            name in fields and fields[name].match in {"exact", "exact_swapped"} and fields[name].score == 1
            for name in ("first_name", "last_name")
        )
    )
    if complete and snapshot.completed_at:
        attempt.identity_verified_at = snapshot.completed_at
        attempt.expires_at = utc(snapshot.completed_at) + timedelta(days=365)
        if attempt.status != "approved" and not (attempt.status == "rejected" and attempt.reviewed_by is not None):
            attempt.status = "review"
    elif snapshot.status in {"failed", "cancelled", "expired"}:
        attempt.status = "rejected" if snapshot.status == "failed" else snapshot.status
        attempt.identity_verified_at = None
        attempt.reviewed_by = None
    elif snapshot.status == "completed" or attempt.identity_verified_at:
        attempt.status = "review"
        attempt.identity_verified_at = None
        attempt.reviewed_by = None
    if attempt.payout_fingerprint != payout_fingerprint(user) and attempt.status == "approved":
        attempt.status = "review"
        attempt.reviewed_by = None
    db.commit()
    log_audit_event(
        "merchant.identity_reconciled", user_id=user.id, attempt_id=attempt.id,
        status=attempt.status, provider_status=snapshot.status, charged_kobo=attempt.fee_charged_kobo,
    )
    return attempt


def refresh_verification(
    db: Session, user_id: int, client: NinjaIdentityClient | None = None,
) -> MerchantVerification:
    attempt = latest_attempt(db, user_id)
    if not attempt:
        raise VerificationError("Start an identity verification first.", 404)
    if not attempt.provider_id:
        raise VerificationError(
            "The provider has not confirmed your link. The fee remains reserved, not charged. Contact support "
            "with the verification reference so it can be reconciled without a duplicate charge.", 409,
        )
    gateway = client or NinjaIdentityClient()
    snapshot = gateway.snapshot(attempt.provider_id)
    flow = gateway.validate_flow(attempt.flow_id)
    return apply_snapshot(db, attempt.id, snapshot, flow)


def cancel_verification(
    db: Session, user_id: int, client: NinjaIdentityClient | None = None,
) -> MerchantVerification:
    attempt = latest_attempt(db, user_id)
    if not attempt or attempt.status not in {"initializing", "pending"}:
        raise VerificationError("There is no unfinished identity link to cancel.", 409)
    gateway = client or NinjaIdentityClient()
    if not attempt.provider_id:
        if utc(attempt.created_at) > datetime.now(timezone.utc) - timedelta(minutes=2):
            raise VerificationError("The provider request is still being confirmed. Try again in two minutes.", 409)
        recovered = gateway.find_reference(attempt.reference)
        if recovered is None:
            raise VerificationError(
                "The provider has not confirmed whether a session exists. Contact support to release the "
                "reservation after confirming no check was billed.", 409,
            )
        if recovered.sandbox or recovered.flow_id != attempt.flow_id:
            raise VerificationError("The recovered session does not match the live verification.", 409)
        db.query(User).filter_by(id=user_id).populate_existing().with_for_update().one()
        attempt = db.query(MerchantVerification).filter_by(id=attempt.id).populate_existing().with_for_update().one()
        attempt.provider_id = recovered.id
        db.commit()
    gateway.cancel(attempt.provider_id)
    return apply_snapshot(
        db, attempt.id, gateway.snapshot(attempt.provider_id), gateway.validate_flow(attempt.flow_id),
    )


def needs_sole_proprietor_evidence(user: User) -> bool:
    profile = user.tax_profile
    return bool(
        profile and bank_requirement(user) == "business_or_sole_proprietor"
        and _bank_words(user.account_name) != _bank_words(profile.cac_registered_name)
    )


async def verify_payout_bank(
    db: Session, user: User, legal_name: str, *, allow_bn_personal: bool = False,
) -> str:
    from app.services.paystack_subaccount_service import PaystackSubaccountService, SubaccountError

    profile = user.tax_profile
    _require_profile_match(user, legal_name)
    if not (user.bank_name and user.account_number and user.account_name):
        raise VerificationError("Save your payout account first.", 409)
    fingerprint = payout_fingerprint(user)
    try:
        service = PaystackSubaccountService(db)
        bank_code = await service.resolve_bank_code(user.bank_name)
        resolved = await service.resolve_account(user.account_number, bank_code)
    except SubaccountError as exc:
        raise VerificationError(
            "Payout account ownership could not be confirmed. No new identity fee was reserved.", 409,
        ) from exc

    account = _bank_words(resolved)
    registered = profile.cac_registered_name if profile and profile.cac_verified else None
    business = _bank_words(registered)
    person = profile_name(user.name).split()
    requirement = bank_requirement(user)
    personal_account = requirement == "personal" or (
        requirement == "business_or_sole_proprietor" and allow_bn_personal
    )
    person_matches = bool(person) and (
        sorted(person) == sorted(profile_name(resolved).split())
        or _has_one_middle_name(user.name, resolved)
    )
    personal_match = personal_account and person_matches and profile_name(resolved) == profile_name(user.account_name)
    if (
        not account or account != _bank_words(user.account_name)
        or (account != business and not personal_match)
    ):
        raise VerificationError(
            "The payout account must belong to the registered business or eligible individual. "
            "Check your saved bank details. Companies need a matching company account.", 409,
        )
    return fingerprint


def submit_business_review(db: Session, user_id: int, reference: str, fingerprint: str) -> None:
    user = db.query(User).filter_by(id=user_id).populate_existing().with_for_update().one()
    attempt = (
        db.query(MerchantVerification).filter_by(user_id=user_id)
        .order_by(MerchantVerification.id.desc()).populate_existing().with_for_update().first()
    )
    db.expire(user, ["tax_profile"])
    if (
        not attempt or attempt.reference != reference or not can_resubmit_business(user, attempt)
        or fingerprint != payout_fingerprint(user)
    ):
        raise VerificationError("Verification or payout details changed. Refresh before submitting.", 409)
    profile = user.tax_profile
    if not profile or not profile.rc_number or not profile.cac_registered_name:
        raise VerificationError("Confirm your CAC registration first.", 409)
    attempt.status = "review"
    attempt.reviewed_by = None
    attempt.review_reference = None
    attempt.business_rc = profile.rc_number
    attempt.business_name = profile.cac_registered_name
    attempt.payout_fingerprint = fingerprint
    db.commit()
    log_audit_event("merchant.business_review_requested", user_id=user_id, attempt_id=attempt.id)


def review_verification(
    db: Session, attempt_id: int, *, admin_id: int, approve: bool,
    evidence_reference: str,
) -> MerchantVerification:
    if not re.fullmatch(r"[A-Za-z0-9:/._ -]{10,200}", evidence_reference):
        raise VerificationError("Enter an auditable business-authority and bank-review evidence reference.", 400)
    attempt = db.get(MerchantVerification, attempt_id)
    if not attempt:
        raise VerificationError("Merchant verification was not found.", 404)
    user = db.query(User).filter_by(id=attempt.user_id).populate_existing().with_for_update().one()
    attempt = db.query(MerchantVerification).filter_by(id=attempt_id).populate_existing().with_for_update().one()
    latest = latest_attempt(db, user.id)
    if not latest or latest.id != attempt.id:
        db.rollback()
        raise VerificationError("This is not the merchant's current verification.", 409)
    if approve and (
        attempt.status != "review" or not attempt.identity_verified_at
        or not attempt.expires_at or utc(attempt.expires_at) <= datetime.now(timezone.utc)
        or attempt.fee_reserved_kobo or attempt.payout_fingerprint != payout_fingerprint(user)
        or (attempt.business_rc and not business_matches(user))
        or (not attempt.business_rc and user.tax_profile and user.tax_profile.cac_verified)
        or user.flagged_for_review
    ):
        db.rollback()
        raise VerificationError(
            "Completed live identity, unchanged business/bank details and current evidence are required.", 409,
        )
    attempt.status = "approved" if approve else "rejected"
    attempt.reviewed_by = admin_id
    attempt.review_reference = evidence_reference
    db.commit()
    log_audit_event(
        "admin.merchant_verification_reviewed", user_id=admin_id,
        merchant_id=user.id, attempt_id=attempt.id, approved=approve, evidence_reference=evidence_reference,
    )
    return attempt


def release_unconfirmed_reservation(
    db: Session, attempt_id: int, *, admin_id: int, evidence_reference: str,
) -> MerchantVerification:
    if not re.fullmatch(r"[A-Za-z0-9:/._ -]{10,200}", evidence_reference):
        raise VerificationError("Enter the provider's auditable no-charge confirmation reference.", 400)
    attempt = db.get(MerchantVerification, attempt_id)
    if not attempt:
        raise VerificationError("Merchant verification was not found.", 404)
    user = db.query(User).filter_by(id=attempt.user_id).populate_existing().with_for_update().one()
    attempt = db.query(MerchantVerification).filter_by(id=attempt_id).populate_existing().with_for_update().one()
    if attempt.status == "rejected" and attempt.fee_reserved_kobo == 0 and attempt.fee_charged_kobo == 0:
        db.rollback()
        return attempt
    if attempt.status not in {"initializing", "rejected", "cancelled", "expired"} or attempt.fee_charged_kobo:
        db.rollback()
        raise VerificationError(
            "Only an unconfirmed or closed, unbilled link reservation can be released this way.", 409,
        )
    if datetime.now(timezone.utc) - utc(attempt.created_at) < timedelta(minutes=2):
        db.rollback()
        raise VerificationError("Link creation may still be in progress. Reconcile it before releasing funds.", 409)
    adjust(
        user, attempt.fee_reserved_kobo, "identity_check_release", reference=attempt.reference, admin_id=admin_id,
        promo=debited_promo_kobo(db, ("identity_check_hold",), attempt.reference),
    )
    released = attempt.fee_reserved_kobo
    attempt.fee_reserved_kobo = 0
    attempt.status = "rejected"
    attempt.reviewed_by = admin_id
    attempt.review_reference = evidence_reference
    db.commit()
    log_audit_event(
        "admin.merchant_identity_reservation_released", user_id=admin_id, merchant_id=user.id,
        attempt_id=attempt.id, released_kobo=released, evidence_reference=evidence_reference,
    )
    return attempt

"""Merchant identity setup and independently authorised business review."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, StrictBool, ValidationError
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.api.dependencies import AdminUserDep
from app.api.rate_limit import limiter
from app.api.routes_admin_auth import get_current_admin
from app.api.routes_auth import get_current_user_id
from app.core.audit import log_audit_event
from app.core.config import settings
from app.core.encryption import decrypt_value
from app.db.session import get_db
from app.models.admin_models import AdminUser
from app.models.models import MerchantVerification, User
from app.services import merchant_verification as service
from app.services.fastcac_service import registry_status_for_review, verify_business_cac
from app.services.merchant_payment_policy import business_matches, payout_fingerprint
from app.services.ninja_identity import NinjaIdentityClient, VerificationError, configured
from app.services.tax_service import TaxProfileService

router = APIRouter(tags=["merchant-verification"])


class CACSetup(BaseModel):
    rc_number: str = Field(min_length=3, max_length=20)
    consent: Literal[True]
    expected_fee_kobo: int = Field(ge=1)
    refresh_status: StrictBool = False


class IdentitySetup(BaseModel):
    identity_only: bool = False
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    reference: UUID
    consent: Literal[True]
    expected_fee_kobo: int = Field(ge=1)


class BusinessSubmission(BaseModel):
    reference: UUID
    consent: Literal[True]


class ReviewSetup(BaseModel):
    approve: bool
    business_authority_confirmed: bool = False
    ownership_structure_confirmed: bool = False
    sole_proprietor_confirmed: StrictBool = False
    evidence_reference: str = Field(min_length=10, max_length=200)


class ReservationRelease(BaseModel):
    provider_no_charge_confirmed: Literal[True]
    evidence_reference: str = Field(min_length=10, max_length=200)


class NinjaEventData(BaseModel):
    verification_id: str = Field(pattern=r"^vs_[A-Za-z0-9]+$")
    flow_id: str
    sandbox: StrictBool


class NinjaEvent(BaseModel):
    event: Literal["verification.completed"]
    event_id: str = Field(min_length=1, max_length=100)
    data: NinjaEventData


@router.get("/merchant-verification")
def status(user_id: int = Depends(get_current_user_id), db: Session = Depends(get_db)) -> dict:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    return service.verification_status(db, user)


@router.post("/merchant-verification/cac")
@limiter.limit("3/minute")
def verify_cac(
    request: Request, data: CACSetup, user_id: AdminUserDep, db: Session = Depends(get_db),
) -> dict:
    TaxProfileService(db).get_or_create_profile(user_id)
    result = verify_business_cac(
        db, user_id, data.rc_number, consent=data.consent, expected_fee_kobo=data.expected_fee_kobo,
        refresh_status=data.refresh_status,
    )
    return {
        "verified": result.profile.cac_verified, "charged_kobo": result.charged_kobo,
        "cac_registry_status": registry_status_for_review(result.profile),
    }


@router.post("/merchant-verification/start")
@limiter.limit("3/minute")
async def start(
    request: Request, data: IdentitySetup, user_id: AdminUserDep, db: Session = Depends(get_db),
) -> dict:
    if not configured():
        raise VerificationError("Identity checks are awaiting provider activation. No charge was made.", 503)
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    if data.identity_only == bool(user.tax_profile and user.tax_profile.cac_verified):
        raise VerificationError("Registration status changed. Refresh and confirm the verification type.", 409)
    # Company identity is collected before settlement readiness. Personal sellers
    # still need their own confirmed bank before the paid identity check.
    fingerprint = (
        payout_fingerprint(user) if business_matches(user)
        else await service.verify_payout_bank(db, user, f"{data.first_name} {data.last_name}")
    )
    from starlette.concurrency import run_in_threadpool

    await run_in_threadpool(
        service.start_verification, db, user_id,
        first_name=data.first_name, last_name=data.last_name,
        reference=str(data.reference), consent=data.consent, expected_fee_kobo=data.expected_fee_kobo,
        verified_payout_fingerprint=fingerprint,
    )
    db.expire(user, ["merchant_verifications"])
    return service.verification_status(db, user)


@router.post("/merchant-verification/business-review")
@limiter.limit("3/minute")
async def submit_business(
    request: Request, data: BusinessSubmission, user_id: AdminUserDep, db: Session = Depends(get_db),
) -> dict:
    from starlette.concurrency import run_in_threadpool

    if not configured():
        raise VerificationError("Identity confirmation is temporarily unavailable.", 503)
    attempt = service.latest_attempt(db, user_id)
    if not attempt or attempt.reference != str(data.reference):
        raise VerificationError("Refresh your verification before submitting.", 409)
    attempt = await run_in_threadpool(service.refresh_verification, db, user_id)
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    if attempt.reference != str(data.reference) or not service.can_resubmit_business(user, attempt):
        raise VerificationError("A current identity check and matching CAC registration are required.", 409)
    names = json.loads(decrypt_value(attempt.encrypted_name) or "[]")
    fingerprint = await service.verify_payout_bank(db, user, " ".join(names), allow_bn_personal=True)
    service.submit_business_review(db, user_id, str(data.reference), fingerprint)
    db.expire(user, ["merchant_verifications"])
    return service.verification_status(db, user)


@router.post("/merchant-verification/refresh")
@limiter.limit("6/minute")
def refresh(request: Request, user_id: AdminUserDep, db: Session = Depends(get_db)) -> dict:
    service.refresh_verification(db, user_id)
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    db.expire(user, ["merchant_verifications"])
    return service.verification_status(db, user)


@router.post("/merchant-verification/cancel")
@limiter.limit("3/minute")
def cancel(request: Request, user_id: AdminUserDep, db: Session = Depends(get_db)) -> dict:
    service.cancel_verification(db, user_id)
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    db.expire(user, ["merchant_verifications"])
    return service.verification_status(db, user)


@router.post("/webhooks/ninja")
async def ninja_webhook(request: Request, db: Session = Depends(get_db)) -> dict:
    raw = await request.body()
    if len(raw) > 65536:
        raise HTTPException(413, "Webhook payload is too large.")
    secret = settings.NINJA_WEBHOOK_SECRET
    if not configured() or not secret:
        raise HTTPException(503, "Identity webhook is not configured.")
    expected = "hmac-sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    received = request.headers.get("x-ninja-signature", "")
    if not hmac.compare_digest(expected, received):
        raise HTTPException(401, "Invalid identity webhook signature.")
    try:
        event = NinjaEvent.model_validate_json(raw)
    except ValidationError as exc:
        raise HTTPException(400, "Invalid live identity event.") from exc
    if event.data.sandbox:
        raise HTTPException(400, "Sandbox identity events cannot verify live merchants.")
    attempt = db.query(MerchantVerification).filter_by(provider_id=event.data.verification_id).one_or_none()
    if not attempt or not attempt.provider_id or attempt.flow_id != event.data.flow_id:
        raise HTTPException(404, "Identity verification was not found.")
    from starlette.concurrency import run_in_threadpool

    gateway = NinjaIdentityClient()
    snapshot = await run_in_threadpool(gateway.snapshot, attempt.provider_id)
    flow = await run_in_threadpool(gateway.validate_flow, attempt.flow_id)
    await run_in_threadpool(service.apply_snapshot, db, attempt.id, snapshot, flow)
    return {"received": True}


@router.get("/admin/merchant-verifications")
def review_queue(
    status: Literal["pending", "approved", "rejected"] = "pending",
    skip: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
    db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    if not admin.is_super_admin:
        raise HTTPException(403, "Super-admin permission is required for merchant verification.")
    current_ids = db.query(func.max(MerchantVerification.id)).group_by(MerchantVerification.user_id)
    query = db.query(MerchantVerification).filter(
        MerchantVerification.id.in_(current_ids),
        or_(
            MerchantVerification.status.in_(["review", "initializing"]),
            and_(
                MerchantVerification.fee_reserved_kobo > 0,
                MerchantVerification.status.in_(["rejected", "cancelled", "expired"]),
            ),
        ) if status == "pending" else MerchantVerification.status == status,
    )
    total = query.count()
    rows = query.order_by(MerchantVerification.id).offset(skip).limit(limit).all()
    log_audit_event("admin.merchant_verification_queue_viewed", user_id=admin.id)
    return {"total": total, "items": [
        {
            "id": row.id, "user_id": row.user_id, "status": row.status,
            "legal_names": json.loads(decrypt_value(row.encrypted_name) or "[]"),
            "business_name": row.business_name, "business_rc": row.business_rc,
            "identity_verified_at": row.identity_verified_at,
            "identity_expires_at": row.expires_at,
            "provider_status": row.provider_status,
            "provider_review": row.provider_outcome == "review",
            "bank_changed": row.payout_fingerprint != payout_fingerprint(row.user),
            "sole_proprietor_evidence_required": service.needs_sole_proprietor_evidence(row.user),
            "cac_checked_at": (
                row.user.tax_profile.cac_verified_at
                if row.business_rc and business_matches(row.user)
                and row.user.tax_profile.rc_number == row.business_rc else None
            ),
            "cac_registry_status": (
                registry_status_for_review(row.user.tax_profile)
                if row.business_rc and business_matches(row.user)
                and row.user.tax_profile.rc_number == row.business_rc else "missing"
            ),
            "cac_status_checked_at": (
                row.user.tax_profile.cac_status_checked_at
                if row.business_rc and business_matches(row.user)
                and row.user.tax_profile.rc_number == row.business_rc else None
            ),
            "reference": row.reference, "provider_id": row.provider_id,
            "reserved_kobo": row.fee_reserved_kobo,
        }
        for row in rows
    ]}


@router.patch("/admin/merchant-verifications/{attempt_id}")
async def review(
    attempt_id: int, data: ReviewSetup, db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    if not admin.is_super_admin:
        raise HTTPException(403, "Super-admin permission is required for merchant verification.")
    attempt = db.get(MerchantVerification, attempt_id)
    if not attempt:
        raise HTTPException(404, "Merchant verification was not found.")
    if data.approve:
        if attempt.business_rc and not (
            data.business_authority_confirmed and data.ownership_structure_confirmed
        ):
            raise HTTPException(400, "Confirm authority, directors and beneficial owners before approval.")
        from starlette.concurrency import run_in_threadpool

        await run_in_threadpool(service.refresh_verification, db, attempt.user_id)
        user = db.get(User, attempt.user_id)
        if user is None:
            raise HTTPException(404, "User not found.")
        names = json.loads(decrypt_value(attempt.encrypted_name) or "[]")
        fingerprint = await service.verify_payout_bank(
            db, user, " ".join(names), allow_bn_personal=data.sole_proprietor_confirmed,
        )
        if fingerprint != attempt.payout_fingerprint:
            raise VerificationError("The merchant must submit their updated bank details for review.", 409)
    result = service.review_verification(
        db, attempt_id, admin_id=admin.id, approve=data.approve, evidence_reference=data.evidence_reference,
    )
    return {"id": result.id, "status": result.status}


@router.post("/admin/merchant-verifications/{attempt_id}/release-reservation")
def release_reservation(
    attempt_id: int, data: ReservationRelease,
    db: Session = Depends(get_db), admin: AdminUser = Depends(get_current_admin),
) -> dict:
    if not admin.is_super_admin:
        raise HTTPException(403, "Super-admin permission is required for verification refunds.")
    result = service.release_unconfirmed_reservation(
        db, attempt_id, admin_id=admin.id, evidence_reference=data.evidence_reference,
    )
    return {"id": result.id, "status": result.status, "reserved_kobo": result.fee_reserved_kobo}

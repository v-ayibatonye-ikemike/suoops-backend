"""CAC registration-record checks, charged only for an exact registry match."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

import httpx
from pydantic import BaseModel, Field, StrictBool, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.audit import log_audit_event
from app.core.config import settings
from app.core.exceptions import InvalidCACError, LookupBalanceExhaustedError, ServiceUnavailableError, TaxError
from app.models.models import User
from app.models.tax_models import TaxProfile
from app.services.merchant_payment_policy import business_names_match, profile_name, utc

logger = logging.getLogger(__name__)


class _RegistryRecord(BaseModel):
    object: Literal["cac_record"]
    number: str = Field(pattern=r"^[0-9]+$")
    type: Literal["BN", "RC", "IT", "LP", "LLP"]
    name: str = Field(min_length=1)
    status: str = Field(min_length=1)
    active: StrictBool


class _SearchResponse(BaseModel):
    object: Literal["list"]
    data: list[_RegistryRecord] = Field(max_length=50)
    has_more: StrictBool
    amount_charged: Decimal = Field(ge=0, allow_inf_nan=False)
    transaction_id: str = Field(min_length=1)


@dataclass(frozen=True)
class RegistrationMatch:
    record: _RegistryRecord
    reference: str
    provider_cost: Decimal


@dataclass(frozen=True)
class VerificationResult:
    profile: TaxProfile
    charged_kobo: int
    registry_status: str | None = None


def _configured() -> bool:
    key = settings.FASTCAC_API_KEY
    return settings.FASTCAC_ENABLED and bool(key and key.startswith("fc_live_"))


def verification_options() -> dict:
    return {
        "provider": "FastCAC",
        "tin": {"available": False, "fee_kobo": None},
        "cac": {"available": _configured(), "fee_kobo": settings.FASTCAC_CAC_COST_KOBO},
    }


def registry_status_for_review(profile: TaxProfile | None) -> Literal["active", "inactive", "stale", "missing"]:
    if not profile or profile.cac_registry_active is None or not profile.cac_status_checked_at:
        return "missing"
    age = datetime.now(timezone.utc) - utc(profile.cac_status_checked_at)
    if age < timedelta(0) or age >= timedelta(days=30):
        return "stale"
    return "active" if profile.cac_registry_active else "inactive"


def _normalize_cac(number: str) -> str:
    match = re.fullmatch(r"(BN|RC|IT|LP|LLP)[\s-]*([0-9]{2,17})", number.strip().upper())
    if not match:
        raise ValueError("Enter your CAC number with its register prefix, for example RC1234567 or BN1234567.")
    return "".join(match.groups())


class FastCACClient:
    BASE_URL = "https://api.fastcac.com/v1"

    def verify_cac(self, identifier: str) -> RegistrationMatch:
        identifier = _normalize_cac(identifier)
        if not _configured():
            raise ServiceUnavailableError("FastCAC", reason="Live registration lookup is not enabled.")
        try:
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                response = client.get(
                    self.BASE_URL + "/businesses/search",
                    headers={"Authorization": f"Bearer {settings.FASTCAC_API_KEY}"},
                    params={"query": identifier},
                )
        except httpx.HTTPError as exc:
            logger.warning("FastCAC transport failure error=%s", type(exc).__name__)
            raise ServiceUnavailableError(
                "FastCAC", reason="The registry search could not be confirmed. No merchant wallet charge was made."
            ) from exc
        if response.status_code != 200:
            logger.warning("FastCAC HTTP failure status=%s", response.status_code)
            raise ServiceUnavailableError(
                "FastCAC", reason="The registry search is unavailable. No merchant wallet charge was made."
            )
        try:
            result = _SearchResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            logger.warning("FastCAC invalid search response")
            raise ServiceUnavailableError("FastCAC", reason="The registry response could not be validated.") from exc
        if not result.transaction_id.strip():
            raise ServiceUnavailableError("FastCAC", reason="The registry search reference is missing.")
        matches = [record for record in result.data if record.type + record.number == identifier]
        if len(matches) > 1 or (not matches and result.has_more):
            raise ServiceUnavailableError("FastCAC", reason="The exact registration could not be confirmed.")
        if not matches:
            raise InvalidCACError(identifier, reason="No exact CAC registration record was found.")
        record = matches[0]
        if not record.name.strip() or not record.status.strip():
            raise ServiceUnavailableError("FastCAC", reason="The registry record is incomplete.")
        return RegistrationMatch(record, result.transaction_id, result.amount_charged)


class BusinessNameMismatch(TaxError):
    def __init__(self) -> None:
        super().__init__(
            message="Your profile business name must match the full CAC registered name, including any "
                    "suffix. Check your profile and registration number. No wallet charge was made.",
            code="TAX304", status_code=409,
        )


def verify_business_cac(
    db: Session,
    user_id: int,
    rc_number: str,
    *,
    consent: bool,
    expected_fee_kobo: int,
    refresh_status: bool = False,
    client: FastCACClient | None = None,
) -> VerificationResult:
    if consent is not True:
        raise ValueError("Your consent is required before sharing your registration number with FastCAC.")
    identifier = _normalize_cac(rc_number)
    try:
        # Refresh cached ORM state under the locks before deciding on a charge or replay.
        user = db.query(User).filter(User.id == user_id).populate_existing().with_for_update().one_or_none()
        if user is None:
            raise ValueError("User not found.")
        profile = (
            db.query(TaxProfile)
            .filter(TaxProfile.user_id == user_id)
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
        if profile is None:
            raise ValueError("Save your tax profile before checking registration.")
        if not profile_name(user.business_name):
            db.rollback()
            raise BusinessNameMismatch()
        if profile.cac_verified and profile.rc_number == identifier and profile.cac_verified_at:
            matches = business_names_match(user.business_name, profile.cac_registered_name)
            if not matches:
                db.rollback()
                raise BusinessNameMismatch()
            status = registry_status_for_review(profile)
            # Reuse a recent inactive result for one day to avoid charging for repeated submissions.
            if not refresh_status or status == "active" or (
                status == "inactive" and profile.cac_status_checked_at
                and datetime.now(timezone.utc) - utc(profile.cac_status_checked_at) < timedelta(days=1)
            ):
                db.rollback()
                return VerificationResult(profile, 0)
        fee = settings.FASTCAC_CAC_COST_KOBO
        if not _configured():
            raise ServiceUnavailableError("FastCAC", reason="Live registration lookup is not configured yet.")
        if expected_fee_kobo != fee:
            raise ValueError("The lookup price changed. Refresh and review the current fee before trying again.")
        balance = int(user.wallet_balance_kobo or 0)
        if balance < fee:
            raise LookupBalanceExhaustedError(balance, fee)
        profile.verification_attempts = (profile.verification_attempts or 0) + 1
        consent_at = datetime.now(timezone.utc).isoformat()
        try:
            match = (client or FastCACClient()).verify_cac(identifier)
            if not business_names_match(user.business_name, match.record.name):
                raise BusinessNameMismatch()
        except (BusinessNameMismatch, InvalidCACError, ServiceUnavailableError):
            db.commit()
            raise
        from app.models.integrity_models import adjust

        adjust(user, -fee, "cac_lookup", note=f"RC {identifier}"[:255])
        if not (
            profile.cac_verified and profile.cac_verified_at and profile.rc_number == identifier
            and business_names_match(profile.cac_registered_name, match.record.name)
        ):
            profile.rc_number = identifier
            profile.cac_registered_name = match.record.name.strip()
            profile.mark_verified(cac=True)
        profile.cac_registry_active = match.record.active
        profile.cac_status_checked_at = datetime.now(timezone.utc)
        profile.last_verification_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(profile)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("FastCAC persistence failed user_id=%s error=%s", user_id, type(exc).__name__)
        raise
    log_audit_event(
        "tax.business_verified",
        user_id=user_id,
        provider="fastcac",
        kind="cac",
        provider_reference=match.reference,
        provider_cost_naira=str(match.provider_cost),
        registry_status=match.record.status,
        consent=True,
        consent_at=consent_at,
        charged_kobo=fee,
        identifier_sha256=hashlib.sha256(identifier.encode()).hexdigest(),
    )
    return VerificationResult(profile, fee, match.record.status)

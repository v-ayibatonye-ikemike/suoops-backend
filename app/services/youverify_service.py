"""Opt-in Youverify business lookups, charged atomically on confirmed matches."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import httpx
from pydantic import BaseModel, StrictBool, StrictInt, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.audit import log_audit_event
from app.core.config import settings
from app.core.exceptions import (
    InvalidCACError,
    InvalidTINError,
    LookupBalanceExhaustedError,
    ServiceUnavailableError,
)
from app.models.models import User
from app.models.tax_models import TaxProfile
from app.utils.validators import normalize_tax_id

logger = logging.getLogger(__name__)
LookupKind = Literal["tin", "cac"]
LOOKUP_KINDS: tuple[LookupKind, ...] = ("tin", "cac")


class _RegistryData(BaseModel):
    id: str
    status: str
    name: str | None = None
    tin: str | None = None
    jtbTin: str | None = None
    registrationNumber: str | None = None


class _RegistryResponse(BaseModel):
    success: StrictBool
    statusCode: StrictInt
    data: _RegistryData


@dataclass(frozen=True)
class VerificationResult:
    profile: TaxProfile
    charged_kobo: int


def _fee(kind: LookupKind) -> int | None:
    return settings.YOUVERIFY_TIN_COST_KOBO if kind == "tin" else settings.YOUVERIFY_CAC_COST_KOBO


def verification_options() -> dict:
    configured = settings.YOUVERIFY_ENABLED and bool(settings.YOUVERIFY_API_KEY)
    return {
        "provider": "Youverify",
        **{kind: {"available": configured and _fee(kind) is not None, "fee_kobo": _fee(kind)} for kind in LOOKUP_KINDS},
    }


def _normalize_cac(number: str) -> str:
    number = re.sub(r"\s+", "", number).upper()
    if not re.fullmatch(r"[A-Z]{2,3}[0-9]{2,17}", number):
        raise ValueError("Enter your CAC registration number with its prefix, for example RC1234567 or BN1234567.")
    return number


class YouverifyClient:
    BASE_URL = "https://api.youverify.co"

    def _lookup(self, kind: LookupKind, identifier: str) -> _RegistryData:
        if not settings.YOUVERIFY_ENABLED or not settings.YOUVERIFY_API_KEY:
            raise ServiceUnavailableError("Youverify", reason="Business verification is not enabled.")
        if kind == "tin":
            path = "/v2/api/verifications/ng/tin"
            payload = {"tin": identifier, "isSubjectConsent": True}
        else:
            path = "/v2/api/verifications/ng/company/basic"
            payload = {"registrationNumber": identifier, "isConsent": True}
        try:
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                response = client.post(
                    self.BASE_URL + path,
                    headers={"token": settings.YOUVERIFY_API_KEY, "Content-Type": "application/json"},
                    json=payload,
                )
        except httpx.HTTPError as exc:
            logger.warning("Youverify transport failure kind=%s error=%s", kind, type(exc).__name__)
            raise ServiceUnavailableError(
                "Youverify", reason="The lookup could not be confirmed. No wallet charge was made."
            ) from exc
        if response.status_code != 200:
            logger.warning("Youverify HTTP failure kind=%s status=%s", kind, response.status_code)
            raise ServiceUnavailableError(
                "Youverify", reason="The provider could not complete this lookup. No wallet charge was made."
            )
        try:
            result = _RegistryResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            logger.warning("Youverify invalid response kind=%s", kind)
            raise ServiceUnavailableError("Youverify", reason="The lookup response could not be validated.") from exc
        if not result.success or result.statusCode != 200:
            raise ServiceUnavailableError("Youverify", reason="The provider did not confirm the lookup.")
        record = result.data
        if record.status == "not_found":
            if kind == "tin":
                raise InvalidTINError(identifier, reason="No matching Youverify record was found.")
            raise InvalidCACError(identifier, reason="No matching Youverify record was found.")
        if record.status != "found" or not record.id.strip() or not record.name or not record.name.strip():
            raise ServiceUnavailableError("Youverify", reason="Verification is incomplete. No wallet charge was made.")
        candidates = [record.tin, record.jtbTin] if kind == "tin" else [record.registrationNumber]
        normalized = [re.sub(r"\s+", "", value).upper() for value in candidates if value]
        if identifier not in normalized:
            raise ServiceUnavailableError(
                "Youverify", reason="The returned identifier did not match the requested business."
            )
        return record

    def verify_tin(self, tin: str) -> _RegistryData:
        return self._lookup("tin", tin)

    def verify_cac(self, rc_number: str) -> _RegistryData:
        return self._lookup("cac", rc_number)


def _verify_business(
    db: Session,
    user_id: int,
    kind: LookupKind,
    identifier: str,
    *,
    consent: bool,
    expected_fee_kobo: int,
    client: YouverifyClient | None,
) -> VerificationResult:
    if consent is not True:
        raise ValueError("Your consent is required before sharing business details with Youverify.")
    identifier = normalize_tax_id(identifier) if kind == "tin" else _normalize_cac(identifier)
    if not identifier:
        raise ValueError("Save your Tax ID before verifying it.")
    try:
        # Serialize checks and wallet debits across workers, including replay after a lost response.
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
            raise ValueError("Save your tax profile before verifying it.")
        if kind == "tin" and profile.tin != identifier:
            raise ValueError("Your saved Tax ID changed. Refresh the profile before verifying it.")
        verified = profile.tin_verified if kind == "tin" else profile.cac_verified and profile.rc_number == identifier
        if verified:
            db.rollback()
            return VerificationResult(profile, 0)
        fee = _fee(kind)
        if not settings.YOUVERIFY_ENABLED or not settings.YOUVERIFY_API_KEY or fee is None:
            raise ServiceUnavailableError(
                "Youverify", reason="Verification and its approved price are not configured yet."
            )
        if expected_fee_kobo != fee:
            raise ValueError("The verification price changed. Refresh and review the current fee before trying again.")
        balance = int(user.wallet_balance_kobo or 0)
        if balance < fee:
            raise LookupBalanceExhaustedError(balance, fee)
        profile.verification_attempts = (profile.verification_attempts or 0) + 1
        consent_at = datetime.now(timezone.utc).isoformat()
        provider = client or YouverifyClient()
        try:
            record = provider.verify_tin(identifier) if kind == "tin" else provider.verify_cac(identifier)
        except (InvalidTINError, InvalidCACError, ServiceUnavailableError):
            db.commit()
            raise
        user.wallet_balance_kobo = balance - fee
        if kind == "cac":
            profile.rc_number = identifier
            profile.cac_registered_name = record.name
        profile.mark_verified(tin=kind == "tin", cac=kind == "cac")
        profile.last_verification_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(profile)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Youverify persistence failed kind=%s user_id=%s", kind, user_id)
        raise
    log_audit_event(
        "tax.business_verified",
        user_id=user_id,
        provider="youverify",
        kind=kind,
        provider_reference=record.id,
        consent=True,
        consent_at=consent_at,
        charged_kobo=fee,
        identifier_sha256=hashlib.sha256(identifier.encode()).hexdigest(),
    )
    return VerificationResult(profile, fee)


def verify_business_tin(
    db: Session,
    user_id: int,
    tin: str,
    *,
    consent: bool,
    expected_fee_kobo: int,
    client: YouverifyClient | None = None,
) -> VerificationResult:
    return _verify_business(
        db, user_id, "tin", tin, consent=consent, expected_fee_kobo=expected_fee_kobo, client=client
    )


def verify_business_cac(
    db: Session,
    user_id: int,
    rc_number: str,
    *,
    consent: bool,
    expected_fee_kobo: int,
    client: YouverifyClient | None = None,
) -> VerificationResult:
    return _verify_business(
        db, user_id, "cac", rc_number, consent=consent, expected_fee_kobo=expected_fee_kobo, client=client
    )

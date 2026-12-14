"""Server-owned merchant eligibility; CAC lookup alone never enables cards."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Literal

from app.core.config import settings
from app.models.models import User


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def profile_name(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def business_names_match(business_name: str | None, registered_name: str | None) -> bool:
    business = profile_name(business_name)
    return bool(business and isinstance(registered_name, str) and business == profile_name(registered_name))


def business_matches(user: User) -> bool:
    profile = user.tax_profile
    if not profile or not profile.cac_verified or not profile.rc_number or not profile.cac_verified_at:
        return False
    return business_names_match(user.business_name, profile.cac_registered_name)


def payout_fingerprint(user: User) -> str:
    profile = user.tax_profile
    verified_at = profile.cac_verified_at if profile else None
    values = [
        profile_name(user.name), user.business_name, user.bank_name, user.account_number, user.account_name,
        profile.rc_number if profile else None,
        profile.cac_registered_name if profile else None,
        utc(verified_at).isoformat() if isinstance(verified_at, datetime) else None,
    ]
    # Legacy personal-account BN approvals did not require sole-owner evidence.
    if profile and (profile.rc_number or "").upper().startswith("BN") and (
        profile_name(user.account_name) != profile_name(profile.cac_registered_name)
    ):
        values.append("bn-sole-owner-review-v1")
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def merchant_tier(user: User) -> Literal["basic", "identity", "business"]:
    attempts = getattr(user, "merchant_verifications", None)
    if not attempts:
        return "basic"
    attempt = attempts[0]
    if not (
        attempt.status == "approved"
        and attempt.identity_verified_at
        and attempt.reviewed_by is not None
        and attempt.review_reference
        and attempt.expires_at and utc(attempt.expires_at) > datetime.now(timezone.utc)
        and user.bank_name and user.account_number and user.account_name
        and not user.flagged_for_review
        and attempt.payout_fingerprint == payout_fingerprint(user)
    ):
        return "basic"
    if not attempt.business_rc:
        return "identity" if not (user.tax_profile and user.tax_profile.cac_verified) else "basic"
    if business_matches(user) and user.tax_profile and attempt.business_rc == user.tax_profile.rc_number:
        return "business"
    return "basic"


def merchant_verified(user: User) -> bool:
    return merchant_tier(user) == "business"


def business_payout_pending(user: User) -> bool:
    profile = getattr(user, "tax_profile", None)
    return bool(profile and profile.cac_verified and not merchant_verified(user))


def public_verification(user: User) -> dict[str, str | bool]:
    tier = merchant_tier(user)
    return {"merchant_tier": tier, "merchant_verified": tier == "business"}


def merchant_collection_provider(user: User) -> Literal["flutterwave", "paystack"]:
    trusted_provider = settings.ESCROW_TRUSTED_COLLECTOR_PROVIDER
    if trusted_provider and merchant_verified(user):
        return trusted_provider
    return "flutterwave" if settings.ESCROW_COLLECTOR_PROVIDER == "flutterwave" else "paystack"


def merchant_uses_platform_balance(user: User) -> bool:
    """Keep automatic rail changes independent of provider-specific subaccounts."""
    return bool(
        settings.ESCROW_TRUSTED_COLLECTOR_PROVIDER or merchant_collection_provider(user) == "flutterwave"
    )


def merchant_cards_available(user: User) -> bool:
    approved = (
        settings.FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED
        if merchant_collection_provider(user) == "flutterwave"
        else settings.PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED
    )
    return bool(not settings.ESCROW_HOLD_BANK_TRANSFER_ONLY and approved and merchant_verified(user))

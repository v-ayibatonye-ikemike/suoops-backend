"""Server-owned merchant eligibility; CAC lookup alone never enables cards."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from app.core.config import settings
from app.models.models import User


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def profile_name(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def business_matches(user: User) -> bool:
    profile = user.tax_profile
    if not profile or not profile.cac_verified or not profile.rc_number or not profile.cac_verified_at:
        return False
    business = profile_name(user.business_name)
    return bool(business and business == profile_name(profile.cac_registered_name))


def payout_fingerprint(user: User) -> str:
    profile = user.tax_profile
    values = [
        profile_name(user.name), user.business_name, user.bank_name, user.account_number, user.account_name,
        profile.rc_number if profile else None,
        profile.cac_registered_name if profile else None,
        utc(profile.cac_verified_at).isoformat() if profile and profile.cac_verified_at else None,
    ]
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def merchant_verified(user: User) -> bool:
    attempts = getattr(user, "merchant_verifications", None)
    if not attempts:
        return False
    attempt = attempts[0]
    return bool(
        attempt.status == "approved"
        and attempt.identity_verified_at
        and attempt.reviewed_by is not None
        and attempt.review_reference
        and attempt.expires_at and utc(attempt.expires_at) > datetime.now(timezone.utc)
        and business_matches(user)
        and user.bank_name and user.account_number and user.account_name
        and not user.flagged_for_review
        and attempt.payout_fingerprint == payout_fingerprint(user)
    )


def merchant_cards_available(user: User) -> bool:
    approved = (
        settings.FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED
        if settings.ESCROW_COLLECTOR_PROVIDER == "flutterwave"
        else settings.PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED
    )
    return bool(not settings.ESCROW_HOLD_BANK_TRANSFER_ONLY and approved and merchant_verified(user))

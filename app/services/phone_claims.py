"""Phone ownership: a number is attached to an account only once it is proven.

Signing up with, or saving, a phone records a *pending claim* on the account
(``User.pending_phone``). Several accounts may claim the same number. The claim
becomes the account's ``phone`` (``phone_verified=True``) only when ownership is
proven: an OTP delivered to that number, or an inbound WhatsApp message from it
while exactly one account has a recent claim. At that point every other account's
pending claim on, or unverified copy of, the number is dropped.
"""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy.orm import Session

from app.models import models
from app.utils.pii import mask_phone

logger = logging.getLogger(__name__)


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def claim_phone(user: models.User, phone: str, now: dt.datetime | None = None) -> None:
    """Record that ``user`` wants ``phone``; it is not attached until proven."""
    user.pending_phone = phone
    user.pending_phone_at = now or dt.datetime.now(dt.UTC)


def claimed_recently(user: models.User, now: dt.datetime | None = None) -> bool:
    from app.services.otp_service import PHONE_CLAIM_WINDOW_SECONDS

    at = _aware(user.pending_phone_at)
    if at is None:
        return False
    return (now or dt.datetime.now(dt.UTC)) - at <= dt.timedelta(seconds=PHONE_CLAIM_WINDOW_SECONDS)


def recent_claimants(db: Session, variants: set[str], now: dt.datetime | None = None) -> list[models.User]:
    """Accounts with a pending claim on any of ``variants`` made inside the claim window."""
    if not variants:
        return []
    rows = db.query(models.User).filter(models.User.pending_phone.in_(list(variants))).all()
    return [user for user in rows if claimed_recently(user, now)]


def confirm_phone(db: Session, user: models.User, phone: str) -> None:
    """Attach a proven ``phone`` to ``user`` and drop every other account's unproven hold on it.

    The caller commits. Raises ``ValueError`` if another account already has it verified.
    """
    from app.utils.phone import get_phone_variants

    variants = list(get_phone_variants(phone) | {phone})
    holders = (
        db.query(models.User)
        .filter(models.User.id != user.id, models.User.phone.in_(variants))
        .with_for_update()
        .all()
    )
    if any(holder.phone_verified for holder in holders):
        raise ValueError("This phone number is already linked to another account")
    for holder in holders:
        logger.info("Releasing unverified phone %s from user %s", mask_phone(phone), holder.id)
        holder.phone = None
    rivals = (
        db.query(models.User)
        .filter(models.User.id != user.id, models.User.pending_phone.in_(variants))
        .all()
    )
    for rival in rivals:
        logger.info("Dropping pending claim on %s by user %s", mask_phone(phone), rival.id)
        rival.pending_phone = None
        rival.pending_phone_at = None
    db.flush()
    user.phone = phone
    user.phone_verified = True
    user.phone_otp = None
    if user.pending_phone in variants:
        user.pending_phone = None
        user.pending_phone_at = None
    db.flush()
    logger.info("Phone %s verified for user %s", mask_phone(phone), user.id)

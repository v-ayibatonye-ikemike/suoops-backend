"""Admin alerts: a short email to the team whenever a new business signs up.

Queued from ``AuthService.complete_signup()`` after the account is committed, so it
can never block or fail a signup. Sent to ``ADMIN_SIGNUP_ALERT_EMAIL``
(defaults to support@suoops.com; set it empty to disable).
The message carries growth context only — never OTPs, bank details, phone numbers,
or anything a support person shouldn't see in an inbox.
"""

from __future__ import annotations

import logging
from datetime import timezone
from urllib.parse import quote

from app.db.session import session_scope
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

ADMIN_BUSINESSES_URL = "https://support.suoops.com/admin/businesses"


def signup_alert(user) -> tuple[str, str]:
    """Return (subject, plain-text body) for a new-signup alert. Pure; safe to test."""
    from app.services.lifecycle_messages import LAGOS, first_name, niche_copy, niche_known

    business = (user.business_name or "").strip() or "(no business name)"
    niche = niche_copy(user).label if niche_known(user) else "not picked yet"
    source = user.utm_source or user.signup_source or "organic"
    created = user.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    when = created.astimezone(LAGOS).strftime("%a %d %b %Y, %H:%M WAT") if created else "just now"
    utm = ", ".join(
        f"{name.removeprefix('utm_')}={value}"
        for name in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
        if (value := getattr(user, name, None))
    )
    lines = [
        "A new business just signed up on SuoOps.",
        "",
        f"Business: {business}",
        f"Owner: {first_name(user)}",
        f"Business type: {niche}",
        f"Source: {source}",
        f"Campaign tags: {utm or 'none'}",
        f"Referral code used: {_referral_code_used(user) or 'none'}",
        f"Signed up: {when}",
        "",
        f"Open in admin: {ADMIN_BUSINESSES_URL}?q={quote(business if user.business_name else str(user.id))}",
    ]
    return f"New signup: {business} ({source})", "\n".join(lines) + "\n"


def _referral_code_used(user) -> str | None:
    from sqlalchemy.orm import object_session

    db = object_session(user)
    if db is None:
        return None
    try:
        from app.models.referral_models import Referral, ReferralCode

        row = (
            db.query(ReferralCode.code)
            .join(Referral, Referral.referral_code_id == ReferralCode.id)
            .filter(Referral.referred_id == user.id)
            .first()
        )
        return row[0] if row else None
    except Exception:  # noqa: BLE001 - extra context only
        logger.debug("Referral lookup failed for signup alert", exc_info=True)
        return None


@celery_app.task(name="admin.notify_new_signup", soft_time_limit=30, time_limit=45)
def notify_admin_new_signup(user_id: int) -> dict:
    from app.core.config import settings
    from app.models.models import User
    from app.utils.smtp import send_email_with_fallback

    recipient = (settings.ADMIN_SIGNUP_ALERT_EMAIL or "").strip()
    if not recipient or "@" not in recipient:
        return {"sent": False, "reason": "not_configured"}
    try:
        with session_scope() as db:
            user = db.query(User).filter(User.id == user_id).one_or_none()
            if user is None:
                return {"sent": False, "reason": "user_not_found"}
            subject, body = signup_alert(user)
        sent = send_email_with_fallback(recipient, subject, None, body, check_suppression=False, from_name="SuoOps")
        return {"sent": bool(sent)}
    except Exception as exc:  # noqa: BLE001 - an alert must never retry-storm or surface to users
        logger.warning("Admin signup alert for user %s failed: %s", user_id, exc)
        return {"sent": False, "reason": "error"}

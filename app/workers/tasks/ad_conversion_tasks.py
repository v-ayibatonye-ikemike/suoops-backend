"""Reports each new signup to Meta and TikTok from the server (see services.ad_conversions).

Queued from ``AuthService.complete_signup()`` after the account is committed, so it
can never block or fail a signup. Retries only temporary failures; the shared event
ID makes a retried event count once.
"""

from __future__ import annotations

import logging

from app.db.session import session_scope
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True,
    name="ads.report_signup",
    max_retries=3,
    default_retry_delay=60,
    soft_time_limit=40,
    time_limit=60,
)
def report_signup_conversion(self, user_id: int, ctx: dict | None = None) -> dict:
    from app.models.models import User
    from app.services.ad_conversions import ConversionError, send_signup_conversions

    try:
        with session_scope() as db:
            user = db.query(User).filter(User.id == user_id).one_or_none()
            if user is None:
                return {"sent": False, "reason": "user_not_found"}
            if user.flagged_for_review:
                return {"sent": False, "reason": "flagged"}
            return send_signup_conversions(user, ctx or {})
    except ConversionError as exc:
        try:
            raise self.retry(exc=exc)
        except ConversionError:
            logger.warning("Signup conversion for user %s gave up: %s", user_id, exc)
            return {"sent": False, "reason": "unavailable"}
    except Exception as exc:  # noqa: BLE001 - ad reporting must never surface to users
        logger.warning("Signup conversion for user %s failed: %s", user_id, type(exc).__name__)
        return {"sent": False, "reason": "error"}

"""Stays automation: guest/host messages, calendar imports and the hosts' morning summary."""

from __future__ import annotations

import datetime as dt
import logging

from app.db.session import session_scope
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="stays.send_checkin_pack", soft_time_limit=60, time_limit=90)
def send_checkin_pack(booking_id: int) -> bool:
    """Queued when a booking is paid; the automation sweep retries anything missed."""
    from app.services import stay_automation

    with session_scope() as db:
        return stay_automation.send_checkin_pack(db, booking_id)


@celery_app.task(name="stays.automation", soft_time_limit=600, time_limit=660)
def run_stay_automation() -> dict:
    """Every 15 minutes: hold-expiry, check-in pack, pre-arrival, check-out, thank-you, caution nudges."""
    from app.services import stay_automation

    with session_scope() as db:
        stats = stay_automation.run(db)
    logger.info("Stay automation: %s", stats)
    return stats


@celery_app.task(name="stays.sync_calendars", soft_time_limit=1500, time_limit=1600)
def sync_stay_calendars() -> dict:
    """Every 30 minutes: re-import external iCal feeds that are due."""
    from app.models.stay_models import StayCalendarSource
    from app.services import stay_calendar, stays

    now = stays.utcnow()
    due = now - stay_calendar.SYNC_INTERVAL + dt.timedelta(minutes=5)
    stats = {"synced": 0, "failed": 0}
    with session_scope() as db:
        ids = [
            sid for (sid,) in db.query(StayCalendarSource.id).filter(
                (StayCalendarSource.last_attempt_at.is_(None)) | (StayCalendarSource.last_attempt_at <= due),
            ).order_by(StayCalendarSource.last_attempt_at.nulls_first()).limit(500)
        ]
        for source_id in ids:
            source = db.get(StayCalendarSource, source_id)
            if source is None:
                continue
            ok = stay_calendar.sync_source(db, source, now)
            stats["synced" if ok else "failed"] += 1
    logger.info("Stay calendar sync: %s", stats)
    return stats


@celery_app.task(name="stays.morning_summary", soft_time_limit=600, time_limit=660)
def send_stay_morning_summary() -> int:
    from app.services import stay_automation

    with session_scope() as db:
        return stay_automation.morning_summary(db)


@celery_app.task(name="stays.nightly_report", soft_time_limit=900, time_limit=960)
def send_stay_nightly_report() -> int:
    """23:00 Lagos: each hotel's occupancy, moves, revenue and balances, once per night."""
    from app.services import hotel

    with session_scope() as db:
        return hotel.send_nightly_reports(db)

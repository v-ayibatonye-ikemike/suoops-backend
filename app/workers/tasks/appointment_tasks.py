from __future__ import annotations

import logging

from app.db.session import session_scope
from app.services import appointments
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="bookings.appointment_reminders", soft_time_limit=300, time_limit=360)
def send_appointment_reminders() -> dict:
    """Every 15 minutes: day-before / 2-hour reminders and the seller's no-reply heads-up."""
    with session_scope() as db:
        stats = appointments.send_reminders(db)
    logger.info("Appointment reminders: %s", stats)
    return stats


@celery_app.task(name="bookings.rebook_nudges", soft_time_limit=600, time_limit=660)
def send_rebook_nudges() -> dict:
    """Daily "time to rebook?" nudges for services with a rebook interval."""
    with session_scope() as db:
        stats = appointments.send_rebook_nudges(db)
    logger.info("Rebook nudges: %s", stats)
    return stats

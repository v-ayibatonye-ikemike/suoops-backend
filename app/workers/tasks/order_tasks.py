from __future__ import annotations

import datetime as dt
import logging

from app.db.session import session_scope
from app.services import storefront_orders
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="storefront.order_reminders", soft_time_limit=300, time_limit=360)
def send_order_reminders() -> dict:
    """Hourly buyer and seller nudges for storefront order requests."""
    with session_scope() as db:
        stats = storefront_orders.send_reminders(db, dt.datetime.now(dt.UTC))
    logger.info("Storefront order reminders: %s", stats)
    return stats

from __future__ import annotations

import logging

from app.db.session import session_scope
from app.services import financial_integrity
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="integrity.reconcile", soft_time_limit=600, time_limit=660)
def reconcile_financial_integrity() -> dict:
    """Reconcile wallets, top-ups and invoice fees; email support about new alerts."""
    with session_scope() as db:
        opened = financial_integrity.reconcile(db)
        checks = sorted({alert.check for alert in opened})
        try:
            notified = financial_integrity.notify_support(opened)
        except Exception:  # noqa: BLE001 - alerts stay visible in the admin console
            logger.exception("Financial integrity notification failed")
            notified = False
    logger.info("Financial integrity reconciliation opened %s alert(s): %s", len(opened), checks)
    return {"opened": len(opened), "checks": checks, "notified": notified}

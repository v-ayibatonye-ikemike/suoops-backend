"""Production board morning digest and end-of-day rider cash summary."""

from __future__ import annotations

import logging

from app.db.session import session_scope
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


@celery_app.task(name="ops.board_digest", soft_time_limit=900, time_limit=960)
def send_board_digests() -> dict:
    """07:00 Lagos: overdue and due-today jobs, once per business per day."""
    from app.services import ops_board

    with session_scope() as db:
        stats = ops_board.send_all_digests(db)
    logger.info("Board digests: %s", stats)
    return stats


@celery_app.task(name="ops.cod_summary", soft_time_limit=900, time_limit=960)
def send_cod_summaries() -> dict:
    """19:00 Lagos: expected vs collected vs handed-over cash per rider, once per business per day."""
    from app.services import cod

    with session_scope() as db:
        stats = cod.send_all_cod_summaries(db)
    logger.info("COD summaries: %s", stats)
    return stats

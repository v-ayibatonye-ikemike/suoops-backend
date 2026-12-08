"""Persist WhatsApp events before acknowledging Meta; Celery is only a wake-up."""

from __future__ import annotations

import logging
from typing import Any

from app.bot.message_processing import accept_payload

logger = logging.getLogger(__name__)


def enqueue_message(payload: dict[str, Any]) -> list[str]:
    return accept_payload(payload)


def dispatch_messages(keys: list[str]) -> None:
    from app.workers.tasks.messaging_tasks import process_whatsapp_inbound

    for key in keys:
        try:
            process_whatsapp_inbound.apply_async(args=[{"inbound_key": key}], retry=False)
        except Exception:
            logger.exception("WhatsApp event %s safely stored; recovery will retry dispatch", key)
            break

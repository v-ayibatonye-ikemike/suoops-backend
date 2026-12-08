from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import uuid
from typing import Any

from redis.exceptions import RedisError
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError, OperationalError

from app.bot.draft_store import DraftStorageError
from app.bot.message_delivery import flush_replies, message_context, reconcile_receipt, reply_purpose
from app.db.session import SessionLocal, session_scope
from app.models.whatsapp_models import WhatsAppConversation, WhatsAppInbound, WhatsAppOutbound

logger = logging.getLogger(__name__)
LEASE_SECONDS = 180
MAX_ATTEMPTS = 5


def _conversation_key(row: WhatsAppInbound) -> str:
    return hashlib.sha256(f"{row.business_id}:{row.sender.lstrip('+')}".encode()).hexdigest()


def split_events(payload: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    """Keep every Meta message/receipt, with a stable business-scoped identity."""
    events: list[tuple[str, str, dict[str, Any]]] = []
    if "entry" not in payload:
        message_id = payload.get("message_id")
        sender = payload.get("from")
        if not message_id or not sender:
            raise ValueError("WhatsApp messages require a sender and message ID")
        business = str(payload.get("business_id") or "default")
        key = hashlib.sha256(f"{business}:message:{message_id}".encode()).hexdigest()
        return [(key, str(sender), payload)]
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            business = str(value.get("metadata", {}).get("phone_number_id") or entry.get("id") or "")
            if not business:
                raise ValueError("WhatsApp webhook is missing its business identity")
            for kind in ("messages", "statuses"):
                for item in value.get(kind, []):
                    if not item.get("id"):
                        raise ValueError("WhatsApp event is missing its message ID")
                    identity = str(item["id"])
                    if kind == "statuses":
                        identity += f":{item.get('status')}:{item.get('timestamp')}"
                    sender = str(item.get("from") or item.get("recipient_id") or "")
                    if not sender:
                        raise ValueError("WhatsApp event is missing its sender")
                    one_value = {key: val for key, val in value.items() if key not in {"messages", "statuses"}}
                    one_value[kind] = [item]
                    single = {"entry": [{"id": entry.get("id"), "changes": [{"value": one_value}]}]}
                    key = hashlib.sha256(f"{business}:{kind}:{identity}".encode()).hexdigest()
                    events.append((key, sender, single))
    return events


def accept_payload(payload: dict[str, Any]) -> list[str]:
    events = split_events(payload)
    keys: list[str] = []
    with SessionLocal() as db:
        for key, sender, single in events:
            if db.get(WhatsAppInbound, key) is None:
                business = str(
                    single.get("business_id")
                    or (single.get("entry") or [{}])[0]
                    .get("changes", [{}])[0]
                    .get("value", {})
                    .get("metadata", {})
                    .get("phone_number_id")
                    or (single.get("entry") or [{}])[0].get("id")
                    or "default"
                )
                try:
                    with db.begin_nested():
                        db.add(
                            WhatsAppInbound(
                                key=key,
                                sender=sender,
                                business_id=business,
                                payload=single,
                                created_at=dt.datetime.now(dt.timezone.utc),
                            )
                        )
                        db.flush()
                except IntegrityError:
                    if db.get(WhatsAppInbound, key) is None:
                        raise
            keys.append(key)
        db.commit()
    return keys


def claim_message(key: str) -> tuple[dict[str, Any], str] | None:
    now = dt.datetime.now(dt.timezone.utc)
    token = str(uuid.uuid4())
    with SessionLocal() as db:
        row = db.get(WhatsAppInbound, key)
        if row is None:
            logger.error("Unknown durable WhatsApp message %s", key)
            return None
        earlier = (
            db.query(WhatsAppInbound.key)
            .filter(
                WhatsAppInbound.sender == row.sender,
                WhatsAppInbound.business_id == row.business_id,
                WhatsAppInbound.state.in_(["pending", "processing"]),
                or_(
                    WhatsAppInbound.created_at < row.created_at,
                    and_(WhatsAppInbound.created_at == row.created_at, WhatsAppInbound.key < row.key),
                ),
            )
            .first()
        )
        if earlier:
            return None
        conversation_key = _conversation_key(row)
        if db.get(WhatsAppConversation, conversation_key) is None:
            try:
                with db.begin_nested():
                    db.add(WhatsAppConversation(key=conversation_key, available_at=now))
                    db.flush()
            except IntegrityError:
                if db.get(WhatsAppConversation, conversation_key) is None:
                    raise
        locked = (
            db.query(WhatsAppConversation)
            .filter(
                WhatsAppConversation.key == conversation_key,
                WhatsAppConversation.available_at <= now,
            )
            .update(
                {
                    WhatsAppConversation.lease_token: token,
                    WhatsAppConversation.available_at: now + dt.timedelta(seconds=LEASE_SECONDS),
                },
                synchronize_session=False,
            )
        )
        if not locked:
            db.rollback()
            return None
        claimed = (
            db.query(WhatsAppInbound)
            .filter(
                WhatsAppInbound.key == key,
                WhatsAppInbound.state.in_(["pending", "processing"]),
                WhatsAppInbound.available_at <= now,
                WhatsAppInbound.attempts < MAX_ATTEMPTS,
            )
            .update(
                {
                    WhatsAppInbound.state: "processing",
                    WhatsAppInbound.attempts: WhatsAppInbound.attempts + 1,
                    WhatsAppInbound.lease_token: token,
                    WhatsAppInbound.available_at: now + dt.timedelta(seconds=LEASE_SECONDS),
                },
                synchronize_session=False,
            )
        )
        if not claimed:
            db.rollback()
            return None
        message_payload = dict(row.payload)
        db.commit()
        return message_payload, token


def finish_message(key: str, token: str, *, error: str | None = None, retry: bool = False) -> None:
    with SessionLocal() as db:
        row = (
            db.query(WhatsAppInbound)
            .filter(
                WhatsAppInbound.key == key,
                WhatsAppInbound.lease_token == token,
                WhatsAppInbound.state == "processing",
            )
            .one_or_none()
        )
        if row is None:
            return
        row.state = "pending" if retry and row.attempts < MAX_ATTEMPTS else ("failed" if error else "completed")
        row.error = error
        row.lease_token = None
        row.available_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=min(60, 2**row.attempts))
        db.query(WhatsAppConversation).filter(
            WhatsAppConversation.key == _conversation_key(row),
            WhatsAppConversation.lease_token == token,
        ).update(
            {
                WhatsAppConversation.lease_token: None,
                WhatsAppConversation.available_at: dt.datetime.now(dt.timezone.utc),
            },
            synchronize_session=False,
        )
        db.commit()


def process_message(key: str) -> None:
    claimed = claim_message(key)
    if claimed is None:
        return
    payload, token = claimed
    reply_keys = {key}
    try:
        from app.bot.nlp_service import NLPService
        from app.bot.whatsapp_adapter import WhatsAppHandler
        from app.core.whatsapp import get_whatsapp_client

        with message_context(key) as context:
            context.reply_keys = reply_keys
            for entry in payload.get("entry", []):
                for change in entry.get("changes", []):
                    for receipt in change.get("value", {}).get("statuses", []):
                        reconcile_receipt(receipt)
            with session_scope() as db:
                handler = WhatsAppHandler(client=get_whatsapp_client(), nlp=NLPService(), db=db)
                asyncio.run(handler.handle_incoming(payload))
            finish_message(key, token, error="handler_failed" if context.failed else None)
    except (OperationalError, RedisError, DraftStorageError):
        logger.exception("Transient failure processing WhatsApp message %s", key)
        finish_message(key, token, error="temporary_storage_failure", retry=True)
    except Exception:
        # Unexpected bugs are terminal, not an instruction to resend a user-facing error five times.
        logger.exception("WhatsApp message %s failed; automatic replay stopped", key)
        finish_message(key, token, error="processing_failed")
    for reply_key in sorted(reply_keys):
        flush_replies(reply_key)
    dispatch_pending(sender_key=key)


def dispatch_pending(*, sender_key: str | None = None, limit: int = 100) -> None:
    from app.workers.tasks.messaging_tasks import process_whatsapp_inbound

    now = dt.datetime.now(dt.timezone.utc)
    with SessionLocal() as db:
        db.query(WhatsAppInbound).filter(
            WhatsAppInbound.state == "processing",
            WhatsAppInbound.available_at <= now,
            WhatsAppInbound.attempts >= MAX_ATTEMPTS,
        ).update(
            {
                WhatsAppInbound.state: "failed",
                WhatsAppInbound.error: "processing_attempts_exhausted",
            },
            synchronize_session=False,
        )
        db.commit()
        query = db.query(WhatsAppInbound.key).filter(
            WhatsAppInbound.state.in_(["pending", "processing"]),
            WhatsAppInbound.available_at <= now,
        )
        if sender_key:
            row = db.get(WhatsAppInbound, sender_key)
            if row:
                query = query.filter(
                    WhatsAppInbound.sender == row.sender,
                    WhatsAppInbound.business_id == row.business_id,
                )
        keys = [row[0] for row in query.order_by(WhatsAppInbound.created_at).limit(limit)]
    for key in keys:
        try:
            process_whatsapp_inbound.delay({"inbound_key": key})
        except Exception:
            logger.exception("WhatsApp message %s persisted; broker dispatch deferred to recovery", key)
            break


def recover_messages() -> None:
    dispatch_pending()
    _queue_terminal_failures()
    flush_replies()
    now = dt.datetime.now(dt.timezone.utc)
    with SessionLocal() as db:
        # Keep deduplication identities, but remove completed customer content after seven days.
        db.query(WhatsAppInbound).filter(
            WhatsAppInbound.state.in_(["completed", "failed"]),
            WhatsAppInbound.created_at < now - dt.timedelta(days=7),
        ).update({WhatsAppInbound.payload: {}}, synchronize_session=False)
        db.query(WhatsAppOutbound).filter(
            WhatsAppOutbound.state.in_(["sent", "delivered", "read", "failed"]),
            WhatsAppOutbound.created_at < now - dt.timedelta(days=7),
        ).update({WhatsAppOutbound.payload: {}}, synchronize_session=False)
        db.query(WhatsAppOutbound).filter(
            WhatsAppOutbound.created_at < now - dt.timedelta(days=30),
        ).delete(synchronize_session=False)
        db.query(WhatsAppConversation).filter(
            WhatsAppConversation.available_at < now - dt.timedelta(days=30),
        ).delete(synchronize_session=False)
        db.query(WhatsAppInbound).filter(
            WhatsAppInbound.state.in_(["completed", "failed"]),
            WhatsAppInbound.created_at < now - dt.timedelta(days=30),
        ).delete(synchronize_session=False)
        db.commit()


def _queue_terminal_failures() -> None:
    from app.bot.message_extractor import extract_message
    from app.core.whatsapp import get_whatsapp_client
    from app.models.models import Invoice

    with SessionLocal() as db:
        has_reply = (
            db.query(WhatsAppOutbound.key)
            .filter(
                WhatsAppOutbound.inbound_key == WhatsAppInbound.key,
                WhatsAppOutbound.purpose.in_(["reply", "invoice.receipt", "failure"]),
            )
            .exists()
        )
        rows = (
            db.query(WhatsAppInbound)
            .filter(
                WhatsAppInbound.state == "failed",
                ~has_reply,
                WhatsAppInbound.created_at > dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7),
            )
            .order_by(WhatsAppInbound.created_at)
            .limit(100)
            .all()
        )
        for row in rows:
            if not row.payload:
                continue
            message = extract_message(row.payload)
            if not message or not message.get("from"):
                continue
            invoice = db.query(Invoice).filter(Invoice.source_message_key == row.key).one_or_none()
            body = (
                f"Invoice *{invoice.invoice_id}* was created, but delivery needs attention. "
                "Do not recreate it; view or share it from your dashboard."
                if invoice
                else "I couldn't finish that request because of a service problem, not your message format. "
                "Please check your invoice list before submitting again, or contact support@suoops.com."
            )
            with message_context(row.key), reply_purpose("failure"):
                get_whatsapp_client().send_text(message["from"], body)

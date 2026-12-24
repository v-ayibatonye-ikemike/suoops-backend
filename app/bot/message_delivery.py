from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

import requests
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.whatsapp_models import WhatsAppOutbound

logger = logging.getLogger(__name__)


class DeliveryStorageError(RuntimeError):
    """A reply was not safely stored; callers must not claim it was sent."""


@dataclass
class MessageContext:
    key: str
    counts: dict[tuple[str, str], int] = field(default_factory=dict)
    failed: bool = False
    invoice_key: str | None = None
    reply_keys: set[str] = field(default_factory=set)
    invoice_id: int | None = None
    standalone_invoice: bool = False


_context: ContextVar[MessageContext | None] = ContextVar("whatsapp_message_context", default=None)
_purpose: ContextVar[str] = ContextVar("whatsapp_reply_purpose", default="reply")


def current_message_key() -> str | None:
    context = _context.get()
    return context.key if context else None


def current_invoice_key() -> str | None:
    context = _context.get()
    return (context.invoice_key or context.key) if context else None


def set_invoice_key(key: str | None) -> None:
    if key is not None and (not isinstance(key, str) or not key or len(key) > 64):
        raise ValueError("Invalid invoice operation key")
    context = _context.get()
    if context is not None:
        context.invoice_key = key


def customer_delivery_status(inbound_key: str) -> str:
    with SessionLocal() as db:
        states = [
            state
            for (state,) in db.query(WhatsAppOutbound.state).filter(
                WhatsAppOutbound.inbound_key == inbound_key,
                WhatsAppOutbound.purpose == "invoice.customer",
            )
        ]
    if not states:
        return "Not confirmed; share the invoice link if needed."
    if "failed" in states:
        return "Failed; invoice is still created. Share its link instead."
    if "uncertain" in states:
        return "Unknown; checking provider receipts. Not automatically resent."
    if all(state in {"delivered", "read"} for state in states):
        return "Delivered" + (" and read." if all(state == "read" for state in states) else ".")
    if any(state in {"pending", "sending"} for state in states):
        return "Queued; delivery not yet confirmed."
    return "Accepted by WhatsApp; delivery not yet confirmed."


def mark_processing_failed() -> None:
    context = _context.get()
    if context:
        context.failed = True


@contextmanager
def message_context(key: str) -> Iterator[MessageContext]:
    context = MessageContext(key)
    token = _context.set(context)
    try:
        yield context
    finally:
        _context.reset(token)


@contextmanager
def reply_purpose(purpose: str) -> Iterator[None]:
    token = _purpose.set(purpose)
    try:
        yield
    finally:
        _purpose.reset(token)


@contextmanager
def invoice_delivery_context(invoice_id: int) -> Iterator[MessageContext]:
    existing = _context.get()
    token = None
    if existing is None:
        existing = MessageContext(
            key=hashlib.sha256(f"invoice:{invoice_id}".encode()).hexdigest(),
            standalone_invoice=True,
        )
        token = _context.set(existing)
    previous_invoice = existing.invoice_id
    existing.invoice_id = invoice_id
    try:
        with reply_purpose("invoice.customer"):
            yield existing
    finally:
        existing.invoice_id = previous_invoice
        if token is not None:
            _context.reset(token)


def queue_reply(payload: dict[str, Any]) -> bool:
    """Return False outside an inbound operation, otherwise durably accept a reply."""
    context = _context.get()
    if context is None:
        return False
    recipient = str(payload["to"])
    purpose = _purpose.get()
    inbound_key = context.invoice_key if purpose.startswith("invoice.") and context.invoice_key else context.key
    slot = (purpose, recipient)
    ordinal = context.counts.get(slot, 0)
    key = hashlib.sha256(f"{inbound_key}:{purpose}:{recipient}:{ordinal}".encode()).hexdigest()
    with SessionLocal() as db:
        if db.get(WhatsAppOutbound, key) is None:
            db.add(
                WhatsAppOutbound(
                    key=key,
                    inbound_key=None if context.standalone_invoice else inbound_key,
                    invoice_id=context.invoice_id,
                    purpose=purpose,
                    payload=payload,
                    created_at=dt.datetime.now(dt.timezone.utc),
                )
            )
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                if db.get(WhatsAppOutbound, key) is None:
                    raise
    context.counts[slot] = ordinal + 1
    context.reply_keys.add(inbound_key)
    return True


def document_attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if payload.get("type") == "document":
        return [payload["document"]]
    if payload.get("type") == "template":
        return [
            parameter["document"]
            for component in payload["template"].get("components", [])
            if component.get("type") == "header"
            for parameter in component.get("parameters", [])
            if parameter.get("type") == "document"
        ]
    return []


def _receipt_failure(receipt: dict[str, Any]) -> str:
    """Keep only Meta's numeric error code; its free text can contain recipient details."""
    errors = receipt.get("errors")
    first = errors[0] if isinstance(errors, list) and errors else None
    code = first.get("code") if isinstance(first, dict) else None
    if re.fullmatch(r"[0-9]{1,7}", str(code)):
        return f"provider_delivery_failed:{code}"
    return "provider_delivery_failed"


def reconcile_receipt(receipt: dict[str, Any]) -> None:
    status = receipt.get("status")
    if not isinstance(status, str) or status not in {"sent", "delivered", "read", "failed"}:
        return
    callback = receipt.get("biz_opaque_callback_data")
    provider_id = receipt.get("id")
    callback = callback if isinstance(callback, str) and callback.strip() else None
    provider_id = provider_id if isinstance(provider_id, str) and provider_id.strip() else None
    if callback is None and provider_id is None:
        logger.warning("Ignoring WhatsApp receipt without a valid message identifier")
        return
    with SessionLocal() as db:
        query = db.query(WhatsAppOutbound).with_for_update()
        if callback:
            row = query.filter(WhatsAppOutbound.key == callback).one_or_none()
        else:
            row = query.filter(WhatsAppOutbound.provider_id == provider_id).one_or_none()
        if row is None:
            return
        previous_state = row.state
        if provider_id:
            row.provider_id = provider_id
        if status == "failed":
            if row.state not in {"delivered", "read"}:
                row.state = "failed"
                row.error = _receipt_failure(receipt)
        elif row.state != "read" and not (row.state == "delivered" and status == "sent"):
            row.state = status
            row.error = None
        if row.state == status and (row.status_at is None or previous_state != status):
            row.status_at = dt.datetime.now(dt.timezone.utc)
        failed_key = row.key if row.state == "failed" and previous_state != "failed" else None
        db.commit()
    if failed_key:
        from app.services.support_incidents import capture_outbound_incident

        capture_outbound_incident(failed_key)


def deliver_reply(key: str) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    with SessionLocal() as db:
        row = db.get(WhatsAppOutbound, key)
        if row is None:
            return
        earlier_query = db.query(WhatsAppOutbound.key).filter(
            WhatsAppOutbound.key != row.key,
            WhatsAppOutbound.inbound_key == row.inbound_key,
            WhatsAppOutbound.payload["to"].as_string() == row.payload["to"],
            WhatsAppOutbound.created_at < row.created_at,
            WhatsAppOutbound.state.in_(["pending", "sending"]),
        )
        if row.inbound_key is None:
            earlier_query = earlier_query.filter(WhatsAppOutbound.invoice_id == row.invoice_id)
        earlier = earlier_query.first()
        if earlier:
            return
        claimed = (
            db.query(WhatsAppOutbound)
            .filter(
                WhatsAppOutbound.key == key,
                WhatsAppOutbound.state == "pending",
                WhatsAppOutbound.available_at <= now,
            )
            .update(
                {
                    WhatsAppOutbound.state: "sending",
                    WhatsAppOutbound.attempts: WhatsAppOutbound.attempts + 1,
                    WhatsAppOutbound.available_at: now + dt.timedelta(seconds=60),
                },
                synchronize_session=False,
            )
        )
        if not claimed:
            return
        db.commit()
        db.refresh(row)
        payload = deepcopy(row.payload)
        payload["biz_opaque_callback_data"] = row.key
        attempts = row.attempts
        purpose = row.purpose
        invoice_id = row.invoice_id

    if purpose == "invoice.dispatch":
        from app.services.invoice_whatsapp import prepare_invoice_delivery

        if prepare_invoice_delivery(key) and invoice_id is not None:
            flush_replies(invoice_id=invoice_id)
        return

    state = "uncertain"
    error: str | None = "delivery_outcome_unknown"
    provider_id: str | None = None
    try:
        from app.bot.whatsapp_client import WhatsAppClient

        if WhatsAppClient._is_test_mode():
            logger.info("WhatsApp outbox %s recorded in test mode; no provider call", key)
            with SessionLocal() as db:
                db.query(WhatsAppOutbound).filter(
                    WhatsAppOutbound.key == key,
                    WhatsAppOutbound.state == "sending",
                ).update({WhatsAppOutbound.state: "test"}, synchronize_session=False)
                db.commit()
            return
        if not settings.WHATSAPP_API_KEY or not settings.WHATSAPP_PHONE_NUMBER_ID:
            raise DeliveryStorageError("WhatsApp delivery is not configured")
        if purpose == "invoice.customer":
            from app.storage.s3_client import s3_client

            for document in document_attachments(payload):
                document["link"] = s3_client.refresh_presigned_url(document["link"])
        response = requests.post(
            f"https://graph.facebook.com/v21.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages",
            headers={"Authorization": f"Bearer {settings.WHATSAPP_API_KEY}", "Content-Type": "application/json"},
            json=payload,
            timeout=10,
        )
        if response.status_code == 429:
            state, error = ("pending" if attempts < 5 else "failed"), "provider_rate_limited"
        elif response.status_code >= 500:
            # An ambiguous server failure must not blindly send the same message again.
            state, error = "uncertain", "provider_outcome_unknown"
        elif response.status_code >= 400:
            state, error = "failed", f"provider_http_{response.status_code}"
        else:
            body = response.json()
            messages = body.get("messages") or []
            if messages and messages[0].get("id"):
                provider_id = str(messages[0]["id"])
                state, error = "sent", None
    except requests.ConnectTimeout:
        state, error = ("pending" if attempts < 5 else "failed"), "provider_connect_timeout"
    except (requests.RequestException, ValueError):
        logger.exception("WhatsApp delivery outcome uncertain for outbox %s", key)
    except DeliveryStorageError:
        logger.exception("WhatsApp outbox configuration failure for %s", key)
        state, error = "failed", "provider_not_configured"

    with SessionLocal() as db:
        # A delivery receipt may have arrived while the HTTP request was in flight.
        db.query(WhatsAppOutbound).filter(
            WhatsAppOutbound.key == key,
            WhatsAppOutbound.state == "sending",
        ).update(
            {
                WhatsAppOutbound.state: state,
                WhatsAppOutbound.error: error,
                WhatsAppOutbound.provider_id: provider_id,
                WhatsAppOutbound.available_at: now + dt.timedelta(seconds=min(300, 2**attempts)),
                WhatsAppOutbound.status_at: dt.datetime.now(dt.timezone.utc),
            },
            synchronize_session=False,
        )
        db.commit()
    if error:
        logger.warning("WhatsApp outbox %s: %s (%s)", key, state, error)
        if state in {"failed", "uncertain"}:
            from app.services.support_incidents import capture_outbound_incident

            capture_outbound_incident(key)


def flush_replies(inbound_key: str | None = None, limit: int = 10, *, invoice_id: int | None = None) -> None:
    with SessionLocal() as db:
        now = dt.datetime.now(dt.timezone.utc)
        # A crashed sender may already have reached Meta. Reconcile, never blindly resend.
        db.query(WhatsAppOutbound).filter(
            WhatsAppOutbound.purpose == "invoice.dispatch",
            WhatsAppOutbound.state == "sending",
            WhatsAppOutbound.available_at < now,
        ).update(
            {WhatsAppOutbound.state: "pending", WhatsAppOutbound.error: "preparation_interrupted"},
            synchronize_session=False,
        )
        interrupted = db.query(WhatsAppOutbound).filter(
            WhatsAppOutbound.state == "sending",
            WhatsAppOutbound.available_at < now,
        )
        interrupted_keys = [row.key for row in interrupted.all() if row.invoice_id is not None]
        interrupted.update(
            {
                WhatsAppOutbound.state: "uncertain",
                WhatsAppOutbound.error: "sender_interrupted",
            },
            synchronize_session=False,
        )
        db.commit()
        query = db.query(WhatsAppOutbound.key).filter(
            WhatsAppOutbound.state == "pending",
            WhatsAppOutbound.available_at <= now,
        )
        if inbound_key:
            query = query.filter(WhatsAppOutbound.inbound_key == inbound_key)
        if invoice_id is not None:
            query = query.filter(WhatsAppOutbound.invoice_id == invoice_id)
        keys = [row[0] for row in query.order_by(WhatsAppOutbound.created_at, WhatsAppOutbound.key).limit(limit)]
    if interrupted_keys:
        from app.services.support_incidents import capture_outbound_incident

        for key in interrupted_keys:
            capture_outbound_incident(key)
    for key in keys:
        deliver_reply(key)

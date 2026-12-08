"""Shared, fail-closed Redis storage for short-lived WhatsApp drafts.

Callers must include ``user_id`` in saved data and check it against the
authenticated merchant before using a loaded draft. Decimal values round-trip
as strings so money is never silently rounded by JSON serialization.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.bot.message_delivery import current_message_key
from app.db.redis_client import get_redis_client


class DraftStorageError(RuntimeError):
    """A draft could not be durably read, saved, or deleted."""


def _key(kind: str, phone: str) -> str:
    if not kind or not kind.replace("_", "").isalnum():
        raise ValueError("Invalid draft kind")
    return f"bot:draft:{kind}:{phone.lstrip('+')}"


def _json_default(value: Any) -> str:
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError("Draft contains an unsupported value")


def encode_draft(data: dict[str, Any]) -> str:
    return json.dumps(data, default=_json_default, allow_nan=False)


def get_draft_message_key(kind: str, phone: str) -> str | None:
    try:
        raw = get_redis_client().get(_key(kind, phone))
        if raw is None:
            return None
        if not isinstance(raw, (str, bytes, bytearray)):
            raise ValueError("Invalid draft record")
        record = json.loads(raw)
        if not isinstance(record, dict):
            raise ValueError("Invalid draft record")
        key = record.get("_last_message_key")
        if key is not None and not isinstance(key, str):
            raise ValueError("Invalid draft message identity")
        return key
    except Exception as exc:
        raise DraftStorageError("Draft processing state could not be loaded. Please retry.") from exc


def load_draft(kind: str, phone: str) -> dict | None:
    """Read the canonical draft; never substitute a stale process cache."""
    try:
        raw = get_redis_client().get(_key(kind, phone))
        if raw is None:
            return None
        if not isinstance(raw, (str, bytes, bytearray)):
            raise ValueError("Invalid draft record")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("user_id"), int):
            raise ValueError("Invalid draft owner or payload")
        data.pop("_last_message_key", None)
        return data
    except Exception as exc:
        raise DraftStorageError("Draft could not be loaded. Please retry.") from exc


def save_draft(kind: str, phone: str, data: dict, ttl_seconds: int) -> None:
    """Save with expiry, raising instead of claiming an in-memory success."""
    if ttl_seconds <= 0 or not isinstance(data.get("user_id"), int):
        raise ValueError("Draft requires a merchant owner and positive TTL")
    try:
        raw = encode_draft({**data, "_last_message_key": current_message_key()})
        if not get_redis_client().setex(_key(kind, phone), ttl_seconds, raw):
            raise RuntimeError("Redis did not acknowledge draft")
    except Exception as exc:
        raise DraftStorageError("Draft was not saved. Please retry.") from exc


def delete_draft(kind: str, phone: str) -> None:
    """Delete canonically before allowing callers to report cancellation."""
    try:
        get_redis_client().delete(_key(kind, phone))
    except Exception as exc:
        raise DraftStorageError("Draft could not be cancelled. Please retry.") from exc

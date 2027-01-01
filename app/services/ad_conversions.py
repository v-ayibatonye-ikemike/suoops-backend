"""Server-side signup conversions for Meta (Conversions API) and TikTok (Events API).

Browser pixels only fire after the visitor accepts cookies, so most signups never
reach the ad platforms. This sends one CompleteRegistration per new business from
the server instead, using the same event ID as the browser pixel so the platforms
count it once.

Privacy: email, phone and user ID are SHA-256 hashed before they leave the server.
Only the event, time, page URL, IP, user agent and the platforms' own click/browser
IDs (fbc/fbp, ttclid/ttp) are sent in clear. Nothing else about the business is
shared. Each platform is off until its access token is set.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

META_API_VERSION = "v21.0"
META_URL = "https://graph.facebook.com/{version}/{pixel_id}/events"
TIKTOK_URL = "https://business-api.tiktok.com/open_api/v1.3/event/track/"
SIGNUP_URL = "https://suoops.com/register"
EVENT = "CompleteRegistration"
TIMEOUT = httpx.Timeout(10.0, connect=5.0)

# Browser-supplied values are only passed on when they look like what the platforms issue.
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~-]{1,255}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
CONTEXT_KEYS = ("fbp", "fbc", "ttp", "ttclid")


class ConversionError(Exception):
    """A temporary failure (network or 5xx) that is worth retrying."""


def sha256(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return hashlib.sha256(value.encode()).hexdigest() if value else None


def clean_token(value: Any) -> str | None:
    """A click/browser ID from the browser, or None if it is missing or malformed."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _TOKEN_RE.fullmatch(value) else None


def clean_event_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _EVENT_ID_RE.fullmatch(value) else None


def signup_event_id(user_id: int, client_event_id: Any = None) -> str:
    """Shared with the browser pixel (``sign_up-<id>``) so the two are deduplicated."""
    return f"sign_up-{clean_event_id(client_event_id) or f'user-{user_id}'}"


def build_signup_context(stored: dict) -> dict[str, str | None]:
    """Picks the safe, size-limited fields from the signup OTP data for the task."""
    ctx: dict[str, str | None] = {key: clean_token(stored.get(key)) for key in CONTEXT_KEYS}
    ctx["event_id"] = clean_event_id(stored.get("signup_event_id"))
    ctx["ip"] = (stored.get("_signup_ip") or "")[:64] or None
    ctx["user_agent"] = (stored.get("_signup_user_agent") or "")[:400] or None
    return ctx


def _digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")


def meta_payload(user, ctx: dict, event_id: str, event_time: int) -> dict:
    phone = _digits(user.phone or user.pending_phone)
    user_data: dict[str, Any] = {
        "em": [h] if (h := sha256(user.email)) else None,
        "ph": [h] if (h := sha256(phone)) else None,
        "external_id": [sha256(str(user.id))],
        "client_ip_address": ctx.get("ip"),
        "client_user_agent": ctx.get("user_agent"),
        "fbp": ctx.get("fbp"),
        "fbc": ctx.get("fbc"),
    }
    return {
        "data": [
            {
                "event_name": EVENT,
                "event_time": event_time,
                "event_id": event_id,
                "action_source": "website",
                "event_source_url": SIGNUP_URL,
                "user_data": {k: v for k, v in user_data.items() if v},
            }
        ]
    }


def tiktok_payload(user, ctx: dict, event_id: str, event_time: int, pixel_id: str) -> dict:
    phone = _digits(user.phone or user.pending_phone)
    user_data: dict[str, Any] = {
        "email": sha256(user.email),
        "phone": sha256(f"+{phone}") if phone else None,
        "external_id": sha256(str(user.id)),
        "ip": ctx.get("ip"),
        "user_agent": ctx.get("user_agent"),
        "ttp": ctx.get("ttp"),
        "ttclid": ctx.get("ttclid"),
    }
    return {
        "event_source": "web",
        "event_source_id": pixel_id,
        "data": [
            {
                "event": EVENT,
                "event_time": event_time,
                "event_id": event_id,
                "user": {k: v for k, v in user_data.items() if v},
                "page": {"url": SIGNUP_URL},
            }
        ],
    }


def _post(platform: str, url: str, *, json: dict, headers: dict | None = None) -> bool:
    try:
        resp = httpx.post(url, json=json, headers=headers, timeout=TIMEOUT)
    except httpx.TransportError as exc:
        raise ConversionError(f"{platform}: {type(exc).__name__}") from exc
    if resp.status_code >= 500:
        raise ConversionError(f"{platform}: HTTP {resp.status_code}")
    body: dict = {}
    try:
        body = resp.json()
    except ValueError:
        pass
    ok = resp.status_code < 300 and (platform != "tiktok" or body.get("code") == 0)
    if not ok:
        # Never log the request: it carries the access token (Meta) and hashed identifiers.
        detail = body.get("error", {}).get("message") if platform == "meta" else body.get("message")
        logger.warning("%s signup conversion rejected: HTTP %s %s", platform, resp.status_code, str(detail)[:200])
    return ok


def send_signup_conversions(user, ctx: dict, *, now: float | None = None) -> dict[str, bool | None]:
    """Sends the signup to each configured platform. None means the platform is not configured."""
    from app.core.config import settings

    event_id = signup_event_id(user.id, ctx.get("event_id"))
    event_time = int(now if now is not None else time.time())
    result: dict[str, bool | None] = {"meta": None, "tiktok": None}

    meta_token = settings.META_CAPI_ACCESS_TOKEN.get_secret_value().strip()
    meta_pixel = (settings.META_PIXEL_ID or "").strip()
    if meta_token and meta_pixel:
        payload = meta_payload(user, ctx, event_id, event_time) | {"access_token": meta_token}
        if settings.META_CAPI_TEST_EVENT_CODE:
            payload["test_event_code"] = settings.META_CAPI_TEST_EVENT_CODE
        result["meta"] = _post("meta", META_URL.format(version=META_API_VERSION, pixel_id=meta_pixel), json=payload)

    tiktok_token = settings.TIKTOK_EVENTS_ACCESS_TOKEN.get_secret_value().strip()
    tiktok_pixel = (settings.TIKTOK_PIXEL_ID or "").strip()
    if tiktok_token and tiktok_pixel:
        payload = tiktok_payload(user, ctx, event_id, event_time, tiktok_pixel)
        if settings.TIKTOK_EVENTS_TEST_EVENT_CODE:
            payload["test_event_code"] = settings.TIKTOK_EVENTS_TEST_EVENT_CODE
        result["tiktok"] = _post("tiktok", TIKTOK_URL, json=payload, headers={"Access-Token": tiktok_token})

    return result

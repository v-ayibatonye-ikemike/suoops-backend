"""Seller social/contact links shown on the public store (link-in-bio).

Every value is normalised to a canonical ``https://`` URL on the network's own
domain, so the public page can render them as plain links without trusting
seller input. Stored values are re-validated on read for defence in depth.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

MAX_CUSTOM_LINKS = 3
MAX_URL_LENGTH = 300
MAX_LABEL_LENGTH = 40

NETWORKS = ("instagram", "tiktok", "facebook", "x", "youtube", "whatsapp", "website")
NETWORK_LABELS = {
    "instagram": "Instagram", "tiktok": "TikTok", "facebook": "Facebook", "x": "X",
    "youtube": "YouTube", "whatsapp": "WhatsApp", "website": "Website",
}
_DOMAINS = {
    "instagram": ("instagram.com",),
    "tiktok": ("tiktok.com",),
    "facebook": ("facebook.com", "fb.com"),
    "x": ("x.com", "twitter.com"),
    "youtube": ("youtube.com", "youtu.be"),
}
_HANDLE = {
    "instagram": re.compile(r"[A-Za-z0-9._]{1,30}"),
    "tiktok": re.compile(r"[A-Za-z0-9._]{2,24}"),
    "x": re.compile(r"[A-Za-z0-9_]{1,15}"),
    "facebook": re.compile(r"[A-Za-z0-9.]{3,50}"),
    "youtube": re.compile(r"[A-Za-z0-9._-]{3,30}"),
}
_HINTS = {
    "instagram": "Instagram: enter your handle (e.g. @mystore) or an instagram.com link.",
    "tiktok": "TikTok: enter your handle (e.g. @mystore) or a tiktok.com link.",
    "facebook": "Facebook: enter your page name or a facebook.com link.",
    "x": "X: enter your handle (e.g. @mystore) or an x.com link.",
    "youtube": "YouTube: enter your @handle or a youtube.com link.",
    "whatsapp": "WhatsApp: enter a phone number like 0803 123 4567 or +234 803 123 4567.",
    "website": "Website: enter a secure link starting with https:// (e.g. https://mystore.com).",
}
# Path/query characters we allow in a stored URL (no quotes, spaces, angle brackets).
_SAFE_REST = re.compile(r"[A-Za-z0-9._~\-/@%+=&?#:,!*;]*")
_HOST = re.compile(r"(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


class LinkError(ValueError):
    """Invalid seller link; the message is safe to show to the seller."""


def _https_url(raw: str, hint: str) -> tuple[str, str, str]:
    """Parse ``raw`` as an https URL, returning (host, path, rest-after-host)."""
    text = raw.strip()
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", text) and not text.lower().startswith("https://"):
        raise LinkError(hint + " Links must start with https://.")
    if "://" not in text:
        text = "https://" + text
    if len(text) > MAX_URL_LENGTH or any(c.isspace() for c in text):
        raise LinkError(hint)
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise LinkError(hint) from exc
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or port or not _HOST.fullmatch(host):
        raise LinkError(hint)
    rest = text.split(parts.netloc, 1)[1]
    if not _SAFE_REST.fullmatch(rest):
        raise LinkError(hint)
    return host, parts.path, rest


def _on_domain(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _social(network: str, raw: str) -> str:
    hint = _HINTS[network]
    value = raw.strip()
    looks_like_url = "/" in value or "://" in value or any(value.lower().startswith(d) for d in _DOMAINS[network])
    if not looks_like_url:
        handle = value.lstrip("@")
        if not _HANDLE[network].fullmatch(handle):
            raise LinkError(hint)
        return {
            "instagram": f"https://www.instagram.com/{handle}",
            "tiktok": f"https://www.tiktok.com/@{handle}",
            "facebook": f"https://www.facebook.com/{handle}",
            "x": f"https://x.com/{handle}",
            "youtube": f"https://www.youtube.com/@{handle}",
        }[network]
    host, path, rest = _https_url(value, hint)
    if not _on_domain(host, _DOMAINS[network]) or path.strip("/") == "":
        raise LinkError(hint)
    return f"https://{host}{rest}"


def whatsapp_digits(raw: str) -> str:
    """Normalise a phone number (Nigerian local format allowed) to wa.me digits."""
    value = raw.strip()
    if value.lower().startswith(("https://wa.me/", "wa.me/")):
        value = value.split("wa.me/", 1)[1].split("?", 1)[0]
    if not re.fullmatch(r"\+?[\d\s()-]{7,22}", value):
        raise LinkError(_HINTS["whatsapp"])
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("0"):
        digits = "234" + digits[1:]
    if not 10 <= len(digits) <= 15 or digits.startswith("0"):
        raise LinkError(_HINTS["whatsapp"])
    return digits


def _website(raw: str, hint: str) -> str:
    host, _, rest = _https_url(raw, hint)
    return f"https://{host}{rest}"


def clean_links(payload: dict) -> dict | None:
    """Validate seller input into the stored shape; empty values are dropped."""
    out: dict = {}
    for network in NETWORKS:
        raw = payload.get(network)
        if raw is None or not str(raw).strip():
            continue
        if not isinstance(raw, str):
            raise LinkError(_HINTS[network])
        if network == "whatsapp":
            out[network] = whatsapp_digits(raw)
        elif network == "website":
            out[network] = _website(raw, _HINTS["website"])
        else:
            out[network] = _social(network, raw)
    custom = []
    for index, item in enumerate(payload.get("custom") or [], start=1):
        label = str((item or {}).get("label") or "").strip()
        url = str((item or {}).get("url") or "").strip()
        if not label and not url:
            continue
        hint = f"Custom link {index}: add a short label and a secure https:// link."
        if not label or len(label) > MAX_LABEL_LENGTH or any(ord(c) < 32 for c in label):
            raise LinkError(hint)
        custom.append({"label": label, "url": _website(url, hint)})
    if len(custom) > MAX_CUSTOM_LINKS:
        raise LinkError(f"You can add up to {MAX_CUSTOM_LINKS} custom links.")
    if custom:
        out["custom"] = custom
    return out or None


def stored_links(stored: dict | None) -> dict:
    """Re-validate stored links, silently dropping anything that no longer passes."""
    if not isinstance(stored, dict):
        return {}
    out: dict = {}
    for key in (*NETWORKS, "custom"):
        if key not in stored:
            continue
        try:
            cleaned = clean_links({key: stored[key]})
        except (LinkError, AttributeError, TypeError):
            continue
        if cleaned:
            out.update(cleaned)
    return out


def public_links(stored: dict | None) -> dict:
    """Public payload: every entry is a ready-to-render https URL."""
    links = stored_links(stored)
    if "whatsapp" in links:
        links["whatsapp"] = f"https://wa.me/{links['whatsapp']}"
    return links


class CustomLinkIn(BaseModel):
    label: str = Field(default="", max_length=MAX_LABEL_LENGTH)
    url: str = Field(default="", max_length=MAX_URL_LENGTH)


class StorefrontLinksIn(BaseModel):
    instagram: str | None = Field(default=None, max_length=MAX_URL_LENGTH)
    tiktok: str | None = Field(default=None, max_length=MAX_URL_LENGTH)
    facebook: str | None = Field(default=None, max_length=MAX_URL_LENGTH)
    x: str | None = Field(default=None, max_length=MAX_URL_LENGTH)
    youtube: str | None = Field(default=None, max_length=MAX_URL_LENGTH)
    whatsapp: str | None = Field(default=None, max_length=40)
    website: str | None = Field(default=None, max_length=MAX_URL_LENGTH)
    custom: list[CustomLinkIn] = Field(default_factory=list, max_length=10)

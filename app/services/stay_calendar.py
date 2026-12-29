"""iCal sync for stay units: a private export feed and SSRF-safe imports of external calendars.

Parsing is a small RFC 5545 subset (VEVENT DTSTART/DTEND/DURATION/UID/STATUS, DATE and
DATE-TIME forms, folded lines) — enough for Airbnb, Booking.com and VRBO feeds without
adding a dependency.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.models.inventory_models import Product
from app.models.stay_models import StayBlock, StayCalendarSource
from app.services import stays

logger = logging.getLogger(__name__)

MAX_SOURCES_PER_UNIT = 5
FETCH_TIMEOUT = 10.0
MAX_BYTES = 1_000_000
MAX_REDIRECTS = 3
MAX_EVENTS = 2000
SYNC_INTERVAL = dt.timedelta(minutes=30)


class CalendarError(ValueError):
    pass


# ── Export ────────────────────────────────────────────────────────────────────


def _ranges(dates: list[dt.date]) -> list[tuple[dt.date, dt.date]]:
    out: list[tuple[dt.date, dt.date]] = []
    for day in sorted(dates):
        if out and out[-1][1] == day:
            out[-1] = (out[-1][0], day + dt.timedelta(days=1))
        else:
            out.append((day, day + dt.timedelta(days=1)))
    return out


def export_ics(db: Session, product: Product, now: dt.datetime | None = None) -> str:
    """Busy nights (no unit left) as all-day events. No guest details, every SUMMARY is "Booked"."""
    now = now or stays.utcnow()
    start = stays.lagos_today(now) - dt.timedelta(days=30)
    full = stays.unavailable_dates(db, product, start, stays.CALENDAR_DAYS + 30, now)
    stamp = now.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//SuoOps//Stays//EN", "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH", "X-WR-CALNAME:SuoOps bookings",
    ]
    for first, end in _ranges(full):
        lines += [
            "BEGIN:VEVENT", f"UID:{product.id}-{first:%Y%m%d}@suoops", f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{first:%Y%m%d}", f"DTEND;VALUE=DATE:{end:%Y%m%d}",
            "SUMMARY:Booked", "TRANSP:OPAQUE", "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# ── Parse ─────────────────────────────────────────────────────────────────────


@dataclass
class Event:
    start: dt.date
    end: dt.date
    uid: str | None = None


_DURATION = re.compile(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw.strip():
            lines.append(raw)
    return lines


def _prop(line: str) -> tuple[str, dict[str, str], str]:
    head, _, value = line.partition(":")
    name, *params = head.split(";")
    parsed = {}
    for param in params:
        key, _, val = param.partition("=")
        parsed[key.upper()] = val.strip('"')
    return name.upper(), parsed, value.strip()


def _when(params: dict[str, str], value: str) -> tuple[dt.date, bool]:
    """Lagos date for an iCal DATE or DATE-TIME value, and whether it had a time."""
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        return dt.datetime.strptime(value[:8], "%Y%m%d").date(), False
    match = re.fullmatch(r"(\d{8}T\d{4,6})(Z?)", value)
    if not match:
        raise CalendarError(f"Bad date {value!r}")
    stamp = match.group(1)
    moment = dt.datetime.strptime(stamp, "%Y%m%dT%H%M%S" if len(stamp) == 15 else "%Y%m%dT%H%M")
    if match.group(2):
        moment = moment.replace(tzinfo=dt.UTC)
    else:
        try:
            moment = moment.replace(tzinfo=ZoneInfo(params["TZID"]) if "TZID" in params else stays.LAGOS)
        except (ZoneInfoNotFoundError, ValueError):
            moment = moment.replace(tzinfo=stays.LAGOS)
    return moment.astimezone(stays.LAGOS).date(), True


def _duration(value: str) -> dt.timedelta | None:
    match = _DURATION.fullmatch(value.lstrip("+"))
    if not match:
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in match.groups())
    return dt.timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def parse_ics(text: str, today: dt.date | None = None) -> list[Event]:
    """Busy nights from an iCal feed. Malformed events are skipped; a non-calendar raises."""
    lines = _unfold(text)
    if not lines or lines[0].strip().upper() != "BEGIN:VCALENDAR":
        raise CalendarError("Not an iCal calendar")
    today = today or stays.lagos_today()
    horizon = today + dt.timedelta(days=stays.MAX_AHEAD_DAYS + 30)
    events: list[Event] = []
    current: dict | None = None
    depth = 0
    for line in lines:
        name, params, value = _prop(line)
        if name == "BEGIN" and value.upper() == "VEVENT":
            current, depth = {}, 0
            continue
        if current is None:
            continue
        if name == "BEGIN":
            depth += 1  # VALARM etc.
            continue
        if name == "END" and value.upper() != "VEVENT":
            depth = max(depth - 1, 0)
            continue
        if name == "END":
            event = _event(current)
            current = None
            if event is None or event.end <= today - dt.timedelta(days=1) or event.start > horizon:
                continue
            events.append(Event(max(event.start, today - dt.timedelta(days=1)), min(event.end, horizon), event.uid))
            if len(events) >= MAX_EVENTS:
                break
            continue
        if depth == 0 and name in ("DTSTART", "DTEND", "DURATION", "UID", "STATUS", "TRANSP"):
            current[name] = (params, value)
    return events


def _event(props: dict) -> Event | None:
    try:
        if "DTSTART" not in props:
            return None
        if props.get("STATUS", ({}, ""))[1].upper() == "CANCELLED":
            return None
        if props.get("TRANSP", ({}, ""))[1].upper() == "TRANSPARENT":
            return None
        start, timed = _when(*props["DTSTART"])
        if "DTEND" in props:
            end, _ = _when(*props["DTEND"])
        elif "DURATION" in props and (length := _duration(props["DURATION"][1])) is not None:
            end = start + dt.timedelta(days=max(length.days, 1 if not timed else 0))
        else:
            end = start + dt.timedelta(days=1)
        if end <= start:
            end = start + dt.timedelta(days=1)  # same-day timed events still take that night
        if (end - start).days > 400:
            return None
        uid = props.get("UID", ({}, None))[1]
        return Event(start, end, (uid or None) and uid[:255])
    except (CalendarError, ValueError):
        return None


# ── Fetch (SSRF-safe) ─────────────────────────────────────────────────────────


def _public_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
        or ip.is_unspecified or not ip.is_global
    )


def validate_url(url: str) -> str:
    url = (url or "").strip()
    if len(url) > 2000:
        raise CalendarError("That calendar link is too long.")
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise CalendarError("Use the calendar's https:// export link.")
    if parts.username or parts.password:
        raise CalendarError("Calendar links can't contain a username or password.")
    if parts.port not in (None, 443):
        raise CalendarError("Calendar links must use the standard https port.")
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise CalendarError("That calendar link isn't reachable from the internet.")
    return url


def _resolve(host: str) -> str:
    """One public IP for ``host``; refuses if ANY resolved address is non-public (SSRF)."""
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise CalendarError("Couldn't find that calendar's server.") from exc
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses or not all(_public_ip(addr) for addr in addresses):
        raise CalendarError("That calendar link isn't reachable from the internet.")
    return addresses[0]


def fetch(url: str) -> str:
    """GET an https iCal feed pinned to a vetted public IP, ≤10s, ≤1 MB, re-vetting redirects."""
    import httpx

    for _ in range(MAX_REDIRECTS + 1):
        url = validate_url(url)
        parts = urlsplit(url)
        host = parts.hostname
        ip = _resolve(host)
        netloc = f"[{ip}]" if ":" in ip else ip
        target = parts._replace(netloc=netloc).geturl()
        headers = {"Host": host, "Accept": "text/calendar, text/plain;q=0.5", "User-Agent": "SuoOps-Calendar/1.0"}
        try:
            with httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=False, trust_env=False) as client:
                with client.stream("GET", target, headers=headers, extensions={"sni_hostname": host}) as resp:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise CalendarError("The calendar link redirected nowhere.")
                        url = urljoin(url, location)
                        continue
                    if resp.status_code != 200:
                        raise CalendarError(f"The calendar server answered {resp.status_code}.")
                    body = bytearray()
                    for chunk in resp.iter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_BYTES:
                            raise CalendarError("That calendar is too large (over 1 MB).")
                    return body.decode(resp.encoding or "utf-8", errors="replace")
        except httpx.HTTPError as exc:
            raise CalendarError("Couldn't download that calendar. Check the link and try again.") from exc
    raise CalendarError("The calendar link redirected too many times.")


# ── Sync ──────────────────────────────────────────────────────────────────────


def sync_source(db: Session, source: StayCalendarSource, now: dt.datetime | None = None) -> bool:
    """Replace this source's imported nights. On failure keep the old ones and record the error."""
    now = now or stays.utcnow()
    source.last_attempt_at = now
    try:
        events = parse_ics(fetch(source.url), stays.lagos_today(now))
    except CalendarError as exc:
        source.last_error = str(exc)[:300]
        db.commit()
        return False
    except Exception:  # noqa: BLE001
        logger.exception("Calendar sync failed for source %s", source.id)
        source.last_error = "Couldn't read that calendar. Check the link and try again."
        db.commit()
        return False
    db.query(StayBlock).filter(StayBlock.source_id == source.id).delete(synchronize_session=False)
    for event in events:
        db.add(StayBlock(
            user_id=source.user_id, product_id=source.product_id, start_date=event.start, end_date=event.end,
            source_id=source.id, units=1, uid=event.uid, note=(source.label or "External calendar")[:200],
        ))
    source.last_synced_at = now
    source.last_error = None
    source.event_count = len(events)
    db.commit()
    return True

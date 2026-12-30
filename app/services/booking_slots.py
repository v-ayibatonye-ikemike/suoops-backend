"""Bookable time slots built from a store's opening hours, service durations and capacity.

Slots start every 30 minutes (Lagos time), must end by closing time and must be at
least an hour away. A slot is free while fewer than ``booking_capacity`` held
bookings overlap it. Pending and invoiced bookings hold their time; declined or
cancelled ones release it.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.models.models import Invoice, StorefrontRequest, User

LAGOS = ZoneInfo("Africa/Lagos")
STEP_MINUTES = 30
DEFAULT_DURATION = 60
LEAD_TIME = dt.timedelta(hours=1)
MAX_DAYS_AHEAD = 60


def service_minutes(products: dict, items) -> int:
    """Total booking length for a cart of services (quantity × each service's duration)."""
    return sum(
        (getattr(products[item.product_id], "duration_minutes", None) or DEFAULT_DURATION) * item.quantity
        for item in items
        if getattr(products[item.product_id], "fulfilment_type", "physical") == "service"
    )


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def _held(
    db: Session, owner_id: int, start: dt.datetime, end: dt.datetime, exclude_id: int | None = None,
) -> list[tuple[dt.datetime, dt.datetime]]:
    """Bookings that still hold time between ``start`` and ``end`` (``exclude_id``: a booking being moved)."""
    query = (
        db.query(StorefrontRequest.needed_by, StorefrontRequest.duration_minutes, Invoice.status,
                 StorefrontRequest.status, StorefrontRequest.fulfilment_status)
        .outerjoin(Invoice, Invoice.id == StorefrontRequest.invoice_id)
        .filter(
            StorefrontRequest.user_id == owner_id,
            StorefrontRequest.duration_minutes.isnot(None),
            StorefrontRequest.needed_by.isnot(None),
            StorefrontRequest.needed_by < end,
            StorefrontRequest.needed_by >= start - dt.timedelta(hours=24),
            StorefrontRequest.status.in_(("pending", "invoiced")),
        )
    )
    if exclude_id is not None:
        query = query.filter(StorefrontRequest.id != exclude_id)
    rows = query.all()
    held = []
    for begins, minutes, invoice_status, status, fulfilment in rows:
        if fulfilment == "cancelled" or (status == "invoiced" and invoice_status in (None, "cancelled")):
            continue
        begins = _aware(begins)
        held.append((begins, begins + dt.timedelta(minutes=minutes)))
    return held


def free_slots(
    db: Session, owner: User, day: dt.date, minutes: int, now: dt.datetime | None = None,
    exclude_id: int | None = None,
) -> list[str]:
    """Start times ("HH:MM", Lagos) on ``day`` where a booking of ``minutes`` fits.

    ``exclude_id`` ignores one existing booking, so it can move into time it overlaps.
    """
    now = now or dt.datetime.now(dt.UTC)
    hours = (owner.storefront_hours or {}).get(str(day.weekday()))
    today = now.astimezone(LAGOS).date()
    if not hours or minutes <= 0 or not today <= day <= today + dt.timedelta(days=MAX_DAYS_AHEAD):
        return []
    opens, closes = _minutes(hours["open"]), _minutes(hours["close"])
    midnight = dt.datetime.combine(day, dt.time(), LAGOS)
    held = _held(db, owner.id, midnight, midnight + dt.timedelta(days=1), exclude_id)
    capacity = max(1, owner.booking_capacity or 1)
    slots = []
    start = opens + (-opens % STEP_MINUTES)
    while start + minutes <= closes:
        begins = midnight + dt.timedelta(minutes=start)
        ends = begins + dt.timedelta(minutes=minutes)
        overlapping = sum(1 for b, e in held if b < ends and begins < e)
        if begins >= now + LEAD_TIME and overlapping < capacity:
            slots.append(f"{start // 60:02d}:{start % 60:02d}")
        start += STEP_MINUTES
    return slots


def is_free(
    db: Session, owner: User, start: dt.datetime, minutes: int, now: dt.datetime | None = None,
    exclude_id: int | None = None,
) -> bool:
    """Whether a booking can start exactly at ``start`` (must be one of the day's free slots)."""
    local = _aware(start).astimezone(LAGOS)
    if local.second or local.microsecond:
        return False
    return local.strftime("%H:%M") in free_slots(db, owner, local.date(), minutes, now, exclude_id)

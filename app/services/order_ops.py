"""Seller-logged orders, delivery jobs and rider links on top of storefront requests.

A rider link is a separate capability token from the buyer's tracking link, so
the seller can revoke or regenerate it without breaking what the buyer has.
Only the rider's latest position is stored, and it is cleared once the order
is completed.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from urllib.parse import quote

from app.core.config import settings
from app.models.models import Invoice, StorefrontRequest, User, utcnow
from app.services import storefront_orders as orders

logger = logging.getLogger(__name__)

# A rider page posts about every 15-20 seconds; closer updates are ignored.
MIN_LOCATION_INTERVAL = dt.timedelta(seconds=10)
RIDER_STATUSES = ("out_for_delivery", "completed")


def rider_url(token: str | None) -> str | None:
    return f"{settings.FRONTEND_URL.rstrip('/')}/ride/{token}" if token else None


def phone_digits(phone: str | None) -> str | None:
    from app.bot.whatsapp_client import WhatsAppClient

    return WhatsAppClient._clean_recipient(phone) if phone else None


def area(address: str | None) -> str | None:
    """The general area of an address (no house numbers), safe to show on a forwarded link."""
    parts = [part.strip() for part in (address or "").split(",") if part.strip()]
    if len(parts) < 2:
        return None
    text = re.sub(r"\d{2,}\w*", "", ", ".join(parts[-2:] if len(parts) > 2 else parts[-1:]))
    return re.sub(r"\s{2,}", " ", text).strip(" ,") or None


def store_name(owner: User | None) -> str:
    return (owner.business_name or owner.name or "the seller") if owner else "the seller"


def pickup_point(row: StorefrontRequest, owner: User | None) -> str | None:
    if row.pickup_address:
        return row.pickup_address
    if owner is None or not owner.storefront_address:
        return None
    return ", ".join(part for part in (owner.storefront_address, owner.storefront_city) if part)


def rider_share_url(row: StorefrontRequest, owner: User | None) -> str | None:
    """wa.me link that sends the rider their link (to the named rider when we have their number)."""
    url = rider_url(row.rider_token)
    if not url:
        return None
    items = ", ".join(f"{line['quantity']} × {line['description']}" for line in row.lines)
    pickup = pickup_point(row, owner)
    lines = [
        f"Delivery for {store_name(owner)}" + (f" (for {row.rider_name})" if row.rider_name else ""),
        f"Items: {items}" if items else None,
        f"Pick up: {pickup}" if pickup else None,
        f"Drop off: {row.delivery_address}" if row.delivery_address else None,
        f"Open this link to start the delivery, share your location and mark it delivered: {url}",
        whatsapp_location_hint(),
    ]
    text = quote("\n".join(line for line in lines if line))
    digits = phone_digits(row.rider_phone)
    return f"https://wa.me/{digits}?text={text}" if digits else f"https://wa.me/?text={text}"


def suoops_whatsapp_display() -> str:
    digits = re.sub(r"\D", "", settings.SUOOPS_WHATSAPP_NUMBER or "")
    if len(digits) == 13 and digits.startswith("234"):
        return f"+234 {digits[3:6]} {digits[6:9]} {digits[9:]}"
    return f"+{digits}" if digits else ""


def whatsapp_location_hint() -> str:
    number = suoops_whatsapp_display()
    where = f"SuoOps on WhatsApp ({number})" if number else "SuoOps on WhatsApp"
    return f"Or send your current location to {where} to update the customer's map."


def clear_location(row: StorefrontRequest) -> None:
    row.rider_lat = row.rider_lng = row.rider_located_at = None


def location_out(row: StorefrontRequest) -> dict | None:
    if row.rider_lat is None or row.rider_lng is None or row.rider_located_at is None:
        return None
    at = row.rider_located_at if row.rider_located_at.tzinfo else row.rider_located_at.replace(tzinfo=dt.UTC)
    return {"lat": round(row.rider_lat, 5), "lng": round(row.rider_lng, 5), "updated_at": at.isoformat()}


def can_share_location(row: StorefrontRequest) -> bool:
    return row.status == "invoiced" and row.fulfilment_status == "out_for_delivery"


def save_location(
    row: StorefrontRequest, lat: float, lng: float, now: dt.datetime | None = None, *, force: bool = False,
) -> bool:
    """Keep only the newest position; returns False when it was too soon after the last one."""
    now = now or utcnow()
    last = row.rider_located_at
    if last is not None and not force:
        last = last if last.tzinfo else last.replace(tzinfo=dt.UTC)
        if now - last < MIN_LOCATION_INTERVAL:
            return False
    row.rider_lat, row.rider_lng, row.rider_located_at = lat, lng, now
    return True


def seller_extras(row: StorefrontRequest) -> dict:
    """Extra fields for the seller's view of an order."""
    return {
        "source": row.source or "store",
        "notes": row.notes,
        "pickup_address": row.pickup_address,
        "rider_name": row.rider_name,
        "rider_phone": row.rider_phone,
        "rider_url": rider_url(row.rider_token),
        "rider_location": location_out(row) if can_share_location(row) else None,
    }


def inbox_extras(row: StorefrontRequest) -> dict:
    """Pending-request fields; the seller typed a logged order's contact details, so they stay visible."""
    extras = seller_extras(row)
    if row.source == "seller":
        extras.update(
            customer_phone=row.customer_phone, customer_email=row.customer_email,
            delivery_address=row.delivery_address,
        )
    return extras


def tracking_extras(row: StorefrontRequest) -> dict:
    """Delivery details for the buyer's tracking page: areas only, and the rider while on the way."""
    if row.fulfilment_method != "delivery":
        return {"delivery": None}
    moving = can_share_location(row)
    return {"delivery": {
        "pickup_area": area(row.pickup_address) if row.pickup_address else None,
        "dropoff_area": area(row.delivery_address),
        "is_job": bool(row.pickup_address),
        "rider_name": ((row.rider_name or "").split(" ")[0] or None) if moving else None,
        "rider_phone": row.rider_phone if moving else None,
        "location": location_out(row) if moving else None,
    }}


def advance(
    db, row: StorefrontRequest, invoice: Invoice | None, status: str, background_tasks, *, by_rider: bool = False,
) -> None:
    """Move an order to its next fulfilment step and tell the buyer (as the seller's own update does).

    When the rider makes the change, the seller is told the order was delivered too.
    """
    from app.models.models import User as UserModel

    row.fulfilment_status = status
    row.fulfilment_updated_at = utcnow()
    if status == "completed":
        clear_location(row)
    owner = db.get(UserModel, row.user_id)
    name = store_name(owner)
    message = f"Update from {name}: {orders.label(status, row.fulfilment_method)}."
    if status == "out_for_delivery" and (row.rider_token or row.rider_located_at):
        message += " Follow the rider on your tracking page while they share their location."
    if status == "completed" and owner is not None and owner.storefront_slug and row.tracking_token:
        message += (
            f"\n\nThank you for your order. Order again: "
            f"{settings.FRONTEND_URL.rstrip('/')}/store/{owner.storefront_slug}?reorder={row.tracking_token}"
        )
    background_tasks.add_task(
        orders.notify_buyer, row.customer_email, name, message, orders.tracking_url(row.tracking_token),
        orders.buyer_phones(row),
    )
    if by_rider and status == "completed" and owner is not None:
        background_tasks.add_task(
            orders.notify_seller, owner.email, owner.phone if owner.phone_verified else None,
            "Order delivered", delivered_message(row),
        )


def delivered_message(row: StorefrontRequest) -> str:
    rider = (row.rider_name or "Your rider").strip()
    customer = (row.customer_name or "the customer").strip()
    when = utcnow().astimezone(dt.timezone(dt.timedelta(hours=1))).strftime("%-I:%M %p")
    return (
        f"✅ {rider} marked order #{row.id} for {customer} as delivered at {when}.\n"
        f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders"
    )


class _AfterCommit:
    """BackgroundTasks stand-in for the WhatsApp worker: runs buyer notifications once the change is saved."""

    def __init__(self) -> None:
        self.tasks: list = []

    def add_task(self, func, *args, **kwargs) -> None:
        self.tasks.append((func, args, kwargs))

    def run(self) -> None:
        for func, args, kwargs in self.tasks:
            try:
                func(*args, **kwargs)
            except Exception:  # noqa: BLE001 - a buyer message must never undo the rider's update
                logger.exception("Rider WhatsApp buyer notification failed")


WHATSAPP_JOB_WINDOW = dt.timedelta(days=30)
LIVE_LOCATION_REPLY = "Live location can't be read by SuoOps. Please tap 📎 → Location → Send your current location."


def rider_jobs(db, sender: str) -> tuple[list[StorefrontRequest], list[StorefrontRequest]]:
    """(on the way, ready to start) delivery orders whose rider phone matches this WhatsApp sender."""
    from app.utils.phone import get_phone_variants

    variants = get_phone_variants(sender)
    if not variants:
        return [], []
    rows = (
        db.query(StorefrontRequest)
        .filter(
            StorefrontRequest.rider_phone.in_(variants),
            StorefrontRequest.status == "invoiced",
            StorefrontRequest.fulfilment_method == "delivery",
            StorefrontRequest.created_at >= utcnow() - WHATSAPP_JOB_WINDOW,
        )
        .order_by(StorefrontRequest.id.desc())
        .with_for_update()
        .limit(20)
        .all()
    )
    moving = [row for row in rows if can_share_location(row) and orders.stage(row, row.invoice) == "out_for_delivery"]
    ready = [row for row in rows if "out_for_delivery" in orders.next_statuses(row, row.invoice)]
    return moving, ready


def rider_whatsapp_location(db, sender: str, message: dict) -> str | None:
    """Handle a location pin (or an unreadable live location) from a rider; None when the sender isn't one.

    One rider has one position: a pin updates every delivery they already have on the way. When none
    is on the way yet, the pin starts only their next job (earliest needed-by time, then the newest),
    so queued customers aren't told their order left before it did.
    """
    moving, ready = rider_jobs(db, sender)
    if not moving and not ready:
        return None
    if message.get("type") == "unsupported":
        return LIVE_LOCATION_REPLY
    try:
        lat, lng = float(message.get("latitude")), float(message.get("longitude"))
    except (TypeError, ValueError):
        return LIVE_LOCATION_REPLY
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return LIVE_LOCATION_REPLY
    notify = _AfterCommit()
    targets = moving
    if not targets:
        far = dt.datetime.max.replace(tzinfo=dt.UTC)
        nxt = min(ready, key=lambda row: (_aware(row.needed_by) or far, -row.id))
        save_location(nxt, lat, lng, force=True)
        advance(db, nxt, nxt.invoice, "out_for_delivery", notify)
        targets = [nxt]
    else:
        for row in targets:
            save_location(row, lat, lng, force=True)
    db.commit()
    notify.run()
    names = list(dict.fromkeys((row.customer_name or "the customer").split(" ")[0] for row in targets))
    who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    plural = "delivery" if len(targets) == 1 else "deliveries"
    return f"Location updated for {who}'s {plural}. Send your current location again anytime to update it."


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)

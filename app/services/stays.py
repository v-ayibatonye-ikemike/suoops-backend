"""Stays: date bookings of rentable units with no double bookings.

A unit is a ``Product`` with ``fulfilment_type="stay"``; ``selling_price`` is its
nightly rate. Nights are Lagos dates in ``[check_in, check_out)``. A unit-night is
taken by:

- active bookings that are secured (the payment the host requires is confirmed, or
  the host logged the booking), whose buyer says they sent a transfer, or that are
  still inside their unpaid hold (``STAY_HOLD`` after creation or the latest payment
  start, mirroring event-ticket seat holds);
- owner blocks and events imported from external calendars.

Expired holds release their dates without any job: availability is always computed.
"""

from __future__ import annotations

import datetime as dt
import logging
import secrets
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.models.inventory_models import Product
from app.models.models import Invoice, StorefrontRequest, User
from app.models.stay_models import StayBlock, StayBooking

logger = logging.getLogger(__name__)

LAGOS = ZoneInfo("Africa/Lagos")
STAY_HOLD = dt.timedelta(hours=2)
HOLD_REMINDER_LEAD = dt.timedelta(minutes=30)
MAX_AHEAD_DAYS = 365
CALENDAR_DAYS = 365
ALL_UNITS = 10_000
CAUTION_LABEL = "Caution fee (refundable)"
CLEANING_LABEL = "Cleaning fee"
HOLDING_STATES = ("secured", "awaiting_confirmation", "held")

DATES_GONE = (
    "Sorry — those dates were booked by someone else while your booking was waiting. "
    "You have not been charged. Please choose other dates."
)
DATES_GONE_BEFORE_TRANSFER = (
    "Sorry — those dates were booked by someone else while your booking was waiting. "
    "Please don't send a transfer; if you already did, contact the host for a refund."
)
NOT_AVAILABLE = "Those dates are not available. Choose other dates."
BOOKING_CLOSED = (
    "This booking was cancelled by the host, so it can't be paid. "
    "Please don't send a transfer; if you already did, contact the host."
)
BOOKING_PASSED = "This booking's check-in date has passed, so it can't be paid. Contact the host to book again."


class StayError(ValueError):
    """A guest-facing validation error; ``status`` is the HTTP status to return."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def lagos_now(now: dt.datetime | None = None) -> dt.datetime:
    return _aware(now or utcnow()).astimezone(LAGOS)


def lagos_today(now: dt.datetime | None = None) -> dt.date:
    return lagos_now(now).date()


def is_stay(product: Product | None) -> bool:
    return getattr(product, "fulfilment_type", None) == "stay"


def nights_of(check_in: dt.date, check_out: dt.date) -> list[dt.date]:
    return [check_in + dt.timedelta(days=i) for i in range((check_out - check_in).days)]


def units_of(product: Product) -> int:
    return max(int(product.units_available or 1), 1)


def _discounted(price: Decimal, product: Product) -> Decimal:
    discount = max(0, min(20, int(product.storefront_discount_percent or 0)))
    if not discount:
        return Decimal(price)
    return (Decimal(price) * (Decimal("100") - discount) / Decimal("100")).quantize(Decimal("0.01"))


def night_price(product: Product, night: dt.date) -> tuple[Decimal, bool]:
    """(price, weekend) for one night. Friday and Saturday nights use the weekend rate."""
    price, weekend, _ = night_price_rule(product, night)
    return price, weekend


def night_price_rule(product: Product, night: dt.date, settings=None) -> tuple[Decimal, bool, str | None]:
    """(price, weekend, price-rule label) for one night, after seasonal rules and the store discount."""
    from app.services import stay_pricing

    if settings is None:
        settings = stay_pricing.unit_settings(product)
    base, weekend, rule = stay_pricing.base_night_price(product, night, settings)
    return _discounted(base, product), weekend, rule


def date_label(check_in: dt.date, check_out: dt.date) -> str:
    """"10–13 Jan", "30 Jan–2 Feb" or "30 Dec 2026–2 Jan 2027"."""
    if check_in.year != check_out.year:
        return f"{check_in.day} {check_in:%b %Y}–{check_out.day} {check_out:%b %Y}"
    if check_in.month != check_out.month:
        return f"{check_in.day} {check_in:%b}–{check_out.day} {check_out:%b}"
    return f"{check_in.day}–{check_out.day} {check_out:%b}"


def long_date(day: dt.date) -> str:
    return f"{day:%a} {day.day} {day:%b %Y}"


# ── Quotes ────────────────────────────────────────────────────────────────────


@dataclass
class Quote:
    product: Product
    check_in: dt.date
    check_out: dt.date
    guests: int
    units: int
    nightly: list[dict] = field(default_factory=list)
    nights_total: Decimal = Decimal("0")
    cleaning_fee: Decimal = Decimal("0")
    caution_fee: Decimal = Decimal("0")
    # Per unit: the nights before a long-stay discount, and the discount taken off them.
    nights_subtotal: Decimal = Decimal("0")
    long_stay_discount: Decimal = Decimal("0")
    long_stay_tier: dict | None = None
    deposit_percent: int | None = None
    balance_due_hours: int | None = None

    @property
    def nights(self) -> int:
        return (self.check_out - self.check_in).days

    @property
    def total(self) -> Decimal:
        return (self.nights_total + self.cleaning_fee + self.caution_fee) * self.units

    def lines(self) -> list[dict]:
        """Invoice lines: the stay, the cleaning fee, then the refundable caution fee."""
        nights = f"{self.nights} night{'s' if self.nights != 1 else ''}"
        discount = f", incl. {self.long_stay_tier['percent']}% long-stay discount" if self.long_stay_discount else ""
        lines = [{
            "description": f"{self.product.name} × {nights} ({date_label(self.check_in, self.check_out)}{discount})",
            "quantity": self.units, "unit_price": self.nights_total, "product_id": self.product.id,
        }]
        if self.cleaning_fee:
            lines.append({"description": CLEANING_LABEL, "quantity": self.units,
                          "unit_price": self.cleaning_fee, "product_id": None})
        if self.caution_fee:
            lines.append({"description": CAUTION_LABEL, "quantity": self.units,
                          "unit_price": self.caution_fee, "product_id": None})
        return lines

    def as_dict(self) -> dict:
        weekday = [n for n in self.nightly if not n["weekend"]]
        weekend = [n for n in self.nightly if n["weekend"]]
        return {
            "product_id": self.product.id, "check_in": self.check_in.isoformat(),
            "check_out": self.check_out.isoformat(), "nights": self.nights, "guests": self.guests,
            "units": self.units, "nightly": self.nightly,
            "weekday_nights": len(weekday), "weekend_nights": len(weekend),
            "nights_total": str(self.nights_total * self.units),
            "cleaning_fee": str(self.cleaning_fee * self.units),
            "caution_fee": str(self.caution_fee * self.units),
            "total": str(self.total), "total_kobo": int(self.total * 100),
            "check_in_time": self.product.check_in_time or "14:00",
            "check_out_time": self.product.check_out_time or "12:00",
            "nights_subtotal": str(self.nights_subtotal * self.units),
            "long_stay_discount": {
                "percent": self.long_stay_tier["percent"], "min_nights": self.long_stay_tier["min_nights"],
                "amount": str(self.long_stay_discount * self.units),
            } if self.long_stay_discount else None,
            **self.deposit_terms(),
        }

    def deposit_terms(self) -> dict:
        """Deposit due now and the balance due before arrival, when the unit asks for a deposit."""
        if not self.deposit_percent:
            return {"deposit_percent": None, "deposit_due": None, "balance_due": None, "balance_due_at": None}
        from app.services import stay_pricing

        deposit = stay_pricing.percent_of(self.total, self.deposit_percent)
        return {
            "deposit_percent": self.deposit_percent, "deposit_due": str(deposit),
            "balance_due": str(self.total - deposit),
            "balance_due_at": balance_due_at(self.product, self.check_in, self.balance_due_hours).isoformat(),
        }


def check_in_moment(product: Product, check_in: dt.date) -> dt.datetime:
    """Check-in date and time in Lagos (aware)."""
    hour, minute = (int(x) for x in (product.check_in_time or "14:00").split(":"))
    return dt.datetime(check_in.year, check_in.month, check_in.day, hour, minute, tzinfo=LAGOS)


def balance_due_at(product: Product, check_in: dt.date, hours: int | None = None) -> dt.datetime:
    from app.services import stay_pricing

    if hours is None:
        hours = stay_pricing.balance_due_hours(stay_pricing.unit_settings(product))
    return check_in_moment(product, check_in) - dt.timedelta(hours=hours)


def quote(
    product: Product, check_in: dt.date, check_out: dt.date, guests: int, units: int = 1,
    now: dt.datetime | None = None, *, enforce_rules: bool = True,
) -> Quote:
    """Price a stay, enforcing the unit's rules. Raises ``StayError`` for invalid requests.

    ``enforce_rules=False`` (host-logged bookings) skips the min/max nights and guest limits.
    """
    if not is_stay(product):
        raise StayError("This item can't be booked by date.", 400)
    today = lagos_today(now)
    if check_out <= check_in:
        raise StayError("Check-out must be after check-in.")
    if check_in < today:
        raise StayError("Check-in can't be in the past.")
    if check_in > today + dt.timedelta(days=MAX_AHEAD_DAYS):
        raise StayError("Bookings open up to 12 months ahead. Choose an earlier check-in date.")
    nights = (check_out - check_in).days
    min_nights = product.min_nights or 1
    if enforce_rules and nights < min_nights:
        raise StayError(f"{product.name} needs a minimum of {min_nights} night{'s' if min_nights != 1 else ''}.")
    if enforce_rules and product.max_nights and nights > product.max_nights:
        raise StayError(f"{product.name} can be booked for at most {product.max_nights} nights.")
    if units < 1 or units > units_of(product):
        raise StayError(f"{product.name}: only {units_of(product)} available to book.")
    if guests < 1:
        raise StayError("Add at least one guest.")
    if enforce_rules and product.max_guests and guests > product.max_guests * units:
        raise StayError(f"{product.name} sleeps at most {product.max_guests * units} guests.")
    from app.services import stay_pricing

    settings = stay_pricing.unit_settings(product)
    result = Quote(product, check_in, check_out, guests, units)
    for night in nights_of(check_in, check_out):
        price, weekend, rule = night_price_rule(product, night, settings)
        entry = {"date": night.isoformat(), "price": str(price), "weekend": weekend}
        if rule:
            entry["rule"] = rule
        result.nightly.append(entry)
        result.nights_subtotal += price
    result.long_stay_tier = stay_pricing.long_stay_tier(settings, nights)
    if result.long_stay_tier:
        result.long_stay_discount = stay_pricing.percent_of(result.nights_subtotal, result.long_stay_tier["percent"])
    result.nights_total = result.nights_subtotal - result.long_stay_discount
    result.deposit_percent = stay_pricing.deposit_percent(settings)
    result.balance_due_hours = stay_pricing.balance_due_hours(settings)
    result.cleaning_fee = Decimal(product.cleaning_fee or 0)
    result.caution_fee = Decimal(product.caution_fee or 0)
    return result


# ── Availability ──────────────────────────────────────────────────────────────


def booking_state(
    booking: StayBooking, request: StorefrontRequest | None, invoice: Invoice | None,
    now: dt.datetime | None = None,
) -> str:
    """cancelled | secured | awaiting_confirmation | held | expired."""
    if booking.status == "cancelled":
        return "cancelled"
    if booking.status == "expired":
        return "expired"
    if request is not None and request.status not in ("pending", "invoiced"):
        return "cancelled"
    if invoice is not None and invoice.status in ("cancelled", "refunded"):
        return "cancelled"
    if booking.secured_at is not None or (invoice is not None and invoice.status == "paid"):
        return "secured"
    if invoice is not None and invoice.status == "awaiting_confirmation":
        return "awaiting_confirmation"
    if _aware(booking.held_at or booking.created_at) >= _aware(now or utcnow()) - STAY_HOLD:
        return "held"
    return "expired"


def _bookings(
    db: Session, product_ids: list[int], start: dt.date, end: dt.date,
) -> list[tuple[StayBooking, StorefrontRequest | None, Invoice | None]]:
    return (
        db.query(StayBooking, StorefrontRequest, Invoice)
        .outerjoin(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id)
        .outerjoin(Invoice, Invoice.id == StorefrontRequest.invoice_id)
        .filter(
            StayBooking.product_id.in_(product_ids), StayBooking.status == "active",
            StayBooking.check_in < end, StayBooking.check_out > start,
        )
        .all()
    )


def _blocks(db: Session, product_ids: list[int], start: dt.date, end: dt.date) -> list[StayBlock]:
    return db.query(StayBlock).filter(
        StayBlock.product_id.in_(product_ids), StayBlock.start_date < end, StayBlock.end_date > start,
    ).all()


def taken_nights(
    db: Session, product_ids: list[int], start: dt.date, end: dt.date, now: dt.datetime | None = None,
    *, exclude_booking_id: int | None = None,
) -> dict[int, dict[dt.date, int]]:
    """Units taken per product per night in ``[start, end)``."""
    taken: dict[int, dict[dt.date, int]] = {pid: defaultdict(int) for pid in product_ids}
    if not product_ids or end <= start:
        return taken
    for booking, request, invoice in _bookings(db, product_ids, start, end):
        if booking.id == exclude_booking_id or booking_state(booking, request, invoice, now) not in HOLDING_STATES:
            continue
        for night in nights_of(max(booking.check_in, start), min(booking.check_out, end)):
            taken[booking.product_id][night] += booking.units or 1
    for block in _blocks(db, product_ids, start, end):
        for night in nights_of(max(block.start_date, start), min(block.end_date, end)):
            taken[block.product_id][night] += block.units or ALL_UNITS
    # An out-of-order room takes one unit off sale for its nights (existing bookings stay).
    for room in out_of_order_rooms(db, product_ids, start, end):
        for night in nights_of(max(room.out_of_order_from, start), min(room.out_of_order_until or end, end)):
            taken[room.product_id][night] += 1
    return taken


def out_of_order_rooms(db: Session, product_ids: list[int], start: dt.date, end: dt.date) -> list:
    from app.models.hotel_models import StayRoom

    return db.query(StayRoom).filter(
        StayRoom.product_id.in_(product_ids), StayRoom.is_active.is_(True),
        StayRoom.out_of_order_from.isnot(None), StayRoom.out_of_order_from < end,
        (StayRoom.out_of_order_until.is_(None)) | (StayRoom.out_of_order_until > start),
    ).all()


def is_available(
    db: Session, product: Product, check_in: dt.date, check_out: dt.date, units: int = 1,
    now: dt.datetime | None = None, *, exclude_booking_id: int | None = None,
) -> bool:
    taken = taken_nights(db, [product.id], check_in, check_out, now, exclude_booking_id=exclude_booking_id)[product.id]
    capacity = units_of(product)
    return all(taken.get(night, 0) + units <= capacity for night in nights_of(check_in, check_out))


def unavailable_dates(
    db: Session, product: Product, start: dt.date, days: int = CALENDAR_DAYS, now: dt.datetime | None = None,
) -> list[dt.date]:
    """Nights (by date) with no unit left. A guest may still check OUT on such a date."""
    end = start + dt.timedelta(days=days)
    taken = taken_nights(db, [product.id], start, end, now)[product.id]
    capacity = units_of(product)
    return sorted(night for night, count in taken.items() if count >= capacity)


def lock_product(db: Session, owner_id: int, product_id: int) -> Product | None:
    """Serialise bookings of one unit: concurrent checkouts wait here, then re-check."""
    return (
        db.query(Product).filter(Product.id == product_id, Product.user_id == owner_id)
        .populate_existing().with_for_update().one_or_none()
    )


def reserve(
    db: Session, owner: User, product: Product, check_in: dt.date, check_out: dt.date, guests: int,
    units: int = 1, *, request: StorefrontRequest | None = None, source: str = "store",
    now: dt.datetime | None = None, secured: bool = False, enforce_rules: bool = True,
) -> tuple[StayBooking, Quote]:
    """Lock the unit, re-check its dates and add a booking (flushed, not committed)."""
    now = now or utcnow()
    locked = lock_product(db, owner.id, product.id)
    if locked is None or not locked.is_active or not is_stay(locked):
        raise StayError("This unit is no longer available.", 400)
    priced = quote(locked, check_in, check_out, guests, units, now, enforce_rules=enforce_rules)
    if not is_available(db, locked, check_in, check_out, units, now):
        raise StayError(NOT_AVAILABLE, 409)
    booking = StayBooking(
        user_id=owner.id, product_id=locked.id, request_id=request.id if request is not None else None,
        check_in=check_in, check_out=check_out, guests=guests, units=units, nightly=priced.nightly,
        nights_total=priced.nights_total * units, cleaning_fee=priced.cleaning_fee * units,
        caution_fee=priced.caution_fee * units, source=source, created_at=now, held_at=now,
        secured_at=now if secured else None,
        caution_status="held" if secured and priced.caution_fee else None,
        id_status="required" if source == "store" and _requires_id(locked) else None,
    )
    db.add(booking)
    db.flush()
    return booking, priced


def _requires_id(product: Product) -> bool:
    from app.services import stay_pricing

    return stay_pricing.requires_guest_id(stay_pricing.unit_settings(product))


def id_cleared(booking: StayBooking) -> bool:
    """True when the guest's ID isn't needed or the host approved it."""
    return booking.id_status in (None, "approved")


def balance_info(
    booking: StayBooking, request: StorefrontRequest | None, invoice: Invoice | None, product: Product | None,
    now: dt.datetime | None = None,
) -> dict | None:
    """Deposit/balance status for a stay paid in two parts; ``None`` when there is no deposit.

    status: deposit_unpaid | not_sent (deposit paid, balance invoice not sent yet) | due | overdue | paid
    | waived (the host let the guest off the balance)
    """
    from app.services import storefront_orders as orders

    if request is None or request.deposit_amount is None or invoice is None:
        return None
    total = Decimal(request.order_total or 0)
    amount = (total - Decimal(request.deposit_amount)).quantize(Decimal("0.01"))
    due_at = balance_due_at(product, booking.check_in) if product is not None else None
    balance = orders.balance_invoice(request)
    if orders.fully_paid(request, invoice):
        status = "paid"
    elif booking.balance_waived_at is not None and invoice.status == "paid":
        status = "waived"
    elif invoice.status != "paid":
        status = "deposit_unpaid"
    elif balance is None:
        status = "not_sent"
    elif due_at is not None and _aware(now or utcnow()) >= due_at:
        status = "overdue"
    else:
        status = "due"
    return {
        "status": status, "amount": str(amount),
        "deposit": str(Decimal(request.deposit_amount).quantize(Decimal("0.01"))),
        "due_at": due_at.isoformat() if due_at else None,
        "invoice_id": balance.invoice_id if balance is not None else None,
    }


def booking_for_request(db: Session, request_id: int) -> StayBooking | None:
    return db.query(StayBooking).filter(StayBooking.request_id == request_id).one_or_none()


def _booking_for_invoice(db: Session, invoice: Invoice) -> tuple[StayBooking | None, StorefrontRequest | None]:
    """The booking an invoice pays for, and whether it is the securing (first) invoice."""
    row = (
        db.query(StayBooking, StorefrontRequest)
        .join(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id)
        .filter(StorefrontRequest.invoice_id == invoice.id)
        .first()
    )
    return (row[0], row[1]) if row else (None, None)


def hold_for_payment(
    db: Session, invoice: Invoice, now: dt.datetime | None = None, *, commit: bool = True,
    message: str = DATES_GONE,
) -> None:
    """Re-check a stay's dates when the guest starts paying, then refresh its hold.

    Mirrors ``tickets.hold_for_payment``: an unpaid booking only holds its dates for
    ``STAY_HOLD``; refuse a payment the host could no longer honour (409, no new hold).
    """
    if invoice.status != "pending" or getattr(invoice, "invoice_type", "revenue") != "revenue":
        return
    booking, request = _booking_for_invoice(db, invoice)
    if booking is None or booking.secured_at is not None:
        return
    if booking.status != "active":
        if commit:
            db.rollback()
        raise HTTPException(409, BOOKING_CLOSED if booking.status == "cancelled" else BOOKING_PASSED)
    now = now or utcnow()
    product = lock_product(db, booking.user_id, booking.product_id)
    db.refresh(booking)
    if product is None or not is_available(
        db, product, booking.check_in, booking.check_out, booking.units, now, exclude_booking_id=booking.id,
    ):
        if commit:
            db.rollback()
        raise HTTPException(409, message)
    booking.held_at = now
    if commit:
        db.commit()
    else:
        db.flush()


def hold_message(ticket_message: str) -> str:
    from app.services import tickets

    return DATES_GONE_BEFORE_TRANSFER if ticket_message == tickets.SOLD_OUT_BEFORE_TRANSFER else DATES_GONE


# ── Invoicing, payment and caution fee ────────────────────────────────────────


def _caution_in_lines(lines: list[dict] | None) -> Decimal:
    total = Decimal("0")
    for line in lines or []:
        if str(line.get("description") or "").lower().startswith("caution fee"):
            total += Decimal(str(line.get("unit_price") or 0)) * Decimal(str(line.get("quantity") or 1))
    return total


def _caution_split(request: StorefrontRequest, caution: Decimal) -> tuple[Decimal, Decimal]:
    """(first invoice, balance invoice) share of the caution fee.

    With a deposit, the caution fee is collected with the balance first (it is usually
    paid closer to arrival); only what the balance can't cover sits on the deposit.
    """
    if request.deposit_amount is None or request.order_total is None:
        return caution, Decimal("0")
    balance = Decimal(request.order_total) - Decimal(request.deposit_amount)
    on_deposit = max(Decimal("0"), caution - balance)
    return on_deposit, caution - on_deposit


def on_request_invoiced(db: Session, request: StorefrontRequest, invoice: Invoice, *, balance: bool) -> None:
    """Hook for the seller invoicing a stay request: re-check dates, refresh the hold, record caution."""
    booking = booking_for_request(db, request.id)
    if booking is None:
        return
    if not balance:
        if booking.status != "active":
            raise ValueError("This booking was cancelled. Decline the request instead.")
        now = utcnow()
        product = lock_product(db, booking.user_id, booking.product_id)
        if product is None or not is_available(
            db, product, booking.check_in, booking.check_out, booking.units, now, exclude_booking_id=booking.id,
        ):
            raise ValueError(
                "Those dates were taken while this request waited (its 2-hour hold ended). "
                "Decline it or contact the guest about other dates.",
            )
        booking.held_at = now
        booking.caution_fee = _caution_in_lines(request.lines)
    first, rest = _caution_split(request, Decimal(booking.caution_fee or 0))
    share = rest if balance else first
    invoice.caution_amount = share or None


def secure(db: Session, invoice: Invoice, now: dt.datetime | None = None) -> StayBooking | None:
    """Mark the booking secured once its first invoice (full or deposit) is paid. Idempotent.

    A payment can land after the hold lapsed (a slow transfer the host confirms later, a
    webhook retry). Re-check the dates under the unit lock: the payment is always kept, but
    if someone else took the nights meanwhile the booking is flagged ``overbooked_at`` and
    the host is told straight away, instead of silently double-booking the unit.
    """
    booking, _ = _booking_for_invoice(db, invoice)
    if booking is None or invoice.status != "paid" or booking.status != "active":
        return None
    if booking.secured_at is None:
        now = now or utcnow()
        product = lock_product(db, booking.user_id, booking.product_id)
        db.refresh(booking)
        if booking.secured_at is not None:
            return booking
        clash = product is None or not is_available(
            db, product, booking.check_in, booking.check_out, booking.units, now, exclude_booking_id=booking.id,
        )
        booking.secured_at = now
        if booking.caution_fee and booking.caution_status is None:
            booking.caution_status = "held"
        if clash:
            booking.overbooked_at = now
        db.commit()
        if clash:
            _alert_overbooked(db, booking)
    return booking


def _alert_overbooked(db: Session, booking: StayBooking) -> None:
    try:
        from app.services import stay_automation

        request = booking.request
        guest = request.customer_name if request is not None else "A guest"
        product = booking.product
        stay_automation.notify_host(
            db.get(User, booking.user_id), "Action needed: double booking",
            f"{guest} paid for {product.name if product else 'a unit'} "
            f"({date_label(booking.check_in, booking.check_out)}) after their 2-hour hold ended, and those "
            "dates were taken meanwhile. The payment is recorded but the guest has NOT been sent the address. "
            "Free the dates and confirm the booking, or cancel it and refund the guest:\n"
            f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/stays/bookings/{booking.id}",
        )
    except Exception:  # noqa: BLE001 - the booking page and calendar still show the flag
        logger.exception("Could not alert host about overbooked stay booking %s", booking.id)


def resolve_overbooking(db: Session, booking: StayBooking, now: dt.datetime | None = None) -> None:
    """Host freed the clashing dates: clear the flag (checked again under the unit lock)."""
    if booking.overbooked_at is None:
        raise StayError("This booking isn't double-booked.", 400)
    if booking.status != "active":
        raise StayError("This booking was cancelled.", 400)
    product = lock_product(db, booking.user_id, booking.product_id)
    if product is None or not is_available(
        db, product, booking.check_in, booking.check_out, booking.units, now, exclude_booking_id=booking.id,
    ):
        raise StayError(
            "Those dates still clash with another booking or block. Cancel or move it first, "
            "or cancel this booking and refund the guest.", 409,
        )
    booking.overbooked_at = None


def on_invoice_paid(db: Session, invoice: Invoice) -> None:
    """Payment hook: secure the booking and send the guest's check-in pack. Never raises."""
    try:
        booking = secure(db, invoice)
        if booking is not None and booking.checkin_pack_sent_at is None and booking.overbooked_at is None:
            try:
                from app.workers.tasks.stay_tasks import send_checkin_pack

                send_checkin_pack.delay(booking.id)
            except Exception:  # noqa: BLE001 - the automation sweep sends it otherwise
                logger.warning("Could not queue check-in pack for stay booking %s", booking.id)
    except Exception:  # noqa: BLE001 - a stay hook must never block a payment
        db.rollback()
        logger.exception("Stay payment hook failed for invoice %s", invoice.invoice_id)


CAUTION_STATUSES = ("refunded", "partly_refunded", "kept")


def settle_caution(
    db: Session, booking: StayBooking, status: str, deducted: Decimal | None, reason: str | None,
    now: dt.datetime | None = None,
) -> None:
    """Record what happened to the caution fee. Kept or deducted amounts become income.

    The refundable part stays excluded from revenue (``Invoice.caution_amount``): it was
    never the host's money. Settling again recomputes from the original split.
    """
    caution = Decimal(booking.caution_fee or 0)
    if caution <= 0:
        raise StayError("This booking has no caution fee.", 400)
    if booking.secured_at is None:
        raise StayError("Record the guest's payment before settling the caution fee.", 400)
    if status == "refunded":
        deducted = Decimal("0")
    elif status == "kept":
        deducted = caution
    elif status == "partly_refunded":
        if deducted is None or not Decimal("0") < deducted < caution:
            raise StayError(f"Enter a deduction between ₦0 and ₦{caution:,.2f}.")
        if not (reason or "").strip():
            raise StayError("Add a reason for the deduction, e.g. a broken item.")
    else:
        raise StayError("Choose refunded, partly_refunded or kept.")
    request = booking.request
    invoices = [request.invoice, request.balance_invoice] if request is not None else []
    first, rest = _caution_split(request, caution) if request is not None else (caution, Decimal("0"))
    shares = {id(inv): share for inv, share in zip(invoices, (first, rest), strict=True) if inv is not None}
    remaining = deducted
    # Take kept money out of the balance invoice's caution first, then the deposit's.
    for inv in reversed([inv for inv in invoices if inv is not None]):
        share = shares[id(inv)]
        take = min(share, remaining)
        remaining -= take
        inv.caution_amount = (share - take) or None
    booking.caution_status = status
    booking.caution_deducted = deducted
    booking.caution_reason = (reason or "").strip()[:300] or None
    booking.caution_settled_at = now or utcnow()


def cancel(db: Session, booking: StayBooking) -> None:
    """Release the dates and close what the guest could still pay (paid invoices stay: refund them).

    Raises ``ValueError`` when an online checkout is unresolved and can't be cancelled.
    """
    from app.services.invoice_service import build_invoice_service

    request = booking.request
    if request is not None:
        if request.status == "pending":
            request.status = "declined"
        svc = None
        for invoice in (request.balance_invoice, request.invoice):
            if invoice is not None and invoice.status in ("pending", "awaiting_confirmation"):
                svc = svc or build_invoice_service(db)
                svc.update_status(booking.user_id, invoice.invoice_id, "cancelled")
    booking.status = "cancelled"


def close_abandoned(db: Session, now: dt.datetime | None = None, limit: int = 2000) -> int:
    """Take dead bookings out of ``active`` so sweeps never page through them.

    Unsecured bookings whose request was declined or whose invoice was cancelled become
    ``cancelled``; unsecured holds whose check-in date has passed become ``expired``.
    Availability is computed either way; this only keeps the active set small.
    """
    from sqlalchemy import or_

    today = lagos_today(now)
    rows = (
        db.query(StayBooking, StorefrontRequest, Invoice)
        .outerjoin(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id)
        .outerjoin(Invoice, Invoice.id == StorefrontRequest.invoice_id)
        .filter(
            StayBooking.status == "active", StayBooking.secured_at.is_(None),
            or_(
                StayBooking.check_in < today,
                StorefrontRequest.status.notin_(("pending", "invoiced")),
                Invoice.status.in_(("cancelled", "refunded")),
            ),
        )
        .order_by(StayBooking.id)
        .limit(limit)
        .all()
    )
    closed = 0
    for booking, request, invoice in rows:
        state = booking_state(booking, request, invoice, now)
        if state == "cancelled":
            booking.status = "cancelled"
        elif state == "expired" and booking.check_in < today:
            booking.status = "expired"
        else:
            continue
        closed += 1
    if closed:
        db.commit()
    return closed


# ── Owner views ───────────────────────────────────────────────────────────────


def booking_out(
    booking: StayBooking, request: StorefrontRequest | None, invoice: Invoice | None, product: Product | None,
    now: dt.datetime | None = None, *, with_guest: bool = True,
) -> dict:
    from app.services import storefront_orders as orders

    state = booking_state(booking, request, invoice, now)
    payment = "unpaid"
    if request is not None and orders.fully_paid(request, invoice):
        payment = "paid"
    elif invoice is not None and invoice.status == "paid":
        payment = "deposit_paid"
    elif invoice is not None and invoice.status == "awaiting_confirmation":
        payment = "awaiting_confirmation"
    elif invoice is None:
        payment = "not_invoiced"
    out = {
        "id": booking.id, "product_id": booking.product_id, "unit_name": product.name if product else None,
        "request_id": booking.request_id, "check_in": booking.check_in.isoformat(),
        "check_out": booking.check_out.isoformat(), "nights": (booking.check_out - booking.check_in).days,
        "guests": booking.guests, "units": booking.units, "state": state, "payment_status": payment,
        "source": booking.source, "invoice_id": invoice.invoice_id if invoice is not None else None,
        "nights_total": str(booking.nights_total), "cleaning_fee": str(booking.cleaning_fee or 0),
        "caution_fee": str(booking.caution_fee or 0), "caution_status": booking.caution_status,
        "caution_deducted": None if booking.caution_deducted is None else str(booking.caution_deducted),
        "caution_reason": booking.caution_reason,
        "overbooked": booking.overbooked_at is not None,
        "hold_expires_at": (
            (_aware(booking.held_at or booking.created_at) + STAY_HOLD).isoformat() if state == "held" else None
        ),
        "created_at": _aware(booking.created_at).isoformat(),
        "checked_in_at": _aware(booking.checked_in_at).isoformat() if booking.checked_in_at else None,
        "checked_out_at": _aware(booking.checked_out_at).isoformat() if booking.checked_out_at else None,
        "id_check": {
            "status": booking.id_status, "uploaded_at": _iso(booking.id_uploaded_at), "note": booking.id_note,
        } if booking.id_status else None,
        "balance": balance_info(booking, request, invoice, product, now),
        "suggested_deposit": _suggested_deposit(booking, product),
        "extra_invoice_ids": list(booking.extra_invoice_ids or []),
    }
    if with_guest:
        out["guest_name"] = request.customer_name if request is not None else None
        # Contact details stay hidden until the seller invoices, like other order requests.
        invoiced = request is not None and (request.status == "invoiced" or request.source == "seller")
        out["guest_phone"] = request.customer_phone if invoiced else None
        out["guest_email"] = request.customer_email if invoiced else None
    return out


def _iso(value: dt.datetime | None) -> str | None:
    return _aware(value).isoformat() if value else None


def _suggested_deposit(booking: StayBooking, product: Product | None) -> str | None:
    from app.services import stay_pricing

    percent = stay_pricing.deposit_percent(stay_pricing.unit_settings(product)) if product is not None else None
    if not percent:
        return None
    total = Decimal(booking.nights_total or 0) + Decimal(booking.cleaning_fee or 0) + Decimal(booking.caution_fee or 0)
    return str(stay_pricing.percent_of(total, percent))


def occupancy(db: Session, owner_id: int, start: dt.date, end: dt.date, now: dt.datetime | None = None) -> dict:
    """Bookings, blocks and imported events across the owner's units for ``[start, end)``."""
    from app.models.stay_models import StayCalendarSource

    products = db.query(Product).filter(
        Product.user_id == owner_id, Product.fulfilment_type == "stay", Product.is_active.is_(True),
    ).order_by(Product.name).all()
    ids = [p.id for p in products]
    pmap = {p.id: p for p in products}
    taken = taken_nights(db, ids, start, end, now)
    bookings = [
        booking_out(b, r, i, pmap.get(b.product_id), now)
        for b, r, i in _bookings(db, ids, start, end) if b.user_id == owner_id
    ] if ids else []
    labels = dict(db.query(StayCalendarSource.id, StayCalendarSource.label).filter(
        StayCalendarSource.user_id == owner_id,
    ).all()) if ids else {}
    blocks = [
        {
            "id": blk.id, "product_id": blk.product_id, "start_date": blk.start_date.isoformat(),
            "end_date": blk.end_date.isoformat(), "note": blk.note, "units": blk.units,
            "kind": "external" if blk.source_id else "blocked", "source_id": blk.source_id,
            "source_label": labels.get(blk.source_id) if blk.source_id else None,
        }
        for blk in (_blocks(db, ids, start, end) if ids else []) if blk.user_id == owner_id
    ]
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "units": [
            {
                "product_id": p.id, "name": p.name, "units_available": units_of(p),
                "full_dates": sorted(
                    night.isoformat() for night, count in taken[p.id].items() if count >= units_of(p)
                ),
                "booked_units_by_date": {
                    night.isoformat(): min(count, units_of(p)) for night, count in sorted(taken[p.id].items())
                },
            }
            for p in products
        ],
        "bookings": sorted(bookings, key=lambda b: (b["check_in"], b["id"])),
        "blocks": sorted(blocks, key=lambda b: (b["start_date"], b["id"])),
    }


def today_moves(db: Session, owner_id: int, day: dt.date, now: dt.datetime | None = None) -> dict:
    rows = (
        db.query(StayBooking, StorefrontRequest, Invoice, Product)
        .join(Product, Product.id == StayBooking.product_id)
        .outerjoin(StorefrontRequest, StorefrontRequest.id == StayBooking.request_id)
        .outerjoin(Invoice, Invoice.id == StorefrontRequest.invoice_id)
        .filter(
            StayBooking.user_id == owner_id, StayBooking.status == "active",
            (StayBooking.check_in == day) | (StayBooking.check_out == day),
        )
        .all()
    )
    arrivals, departures = [], []
    for booking, request, invoice, product in rows:
        if booking_state(booking, request, invoice, now) not in HOLDING_STATES:
            continue
        out = booking_out(booking, request, invoice, product, now)
        (arrivals if booking.check_in == day else departures).append(out)
    return {"date": day.isoformat(), "arrivals": arrivals, "departures": departures}


def ensure_ical_token(product: Product) -> str:
    if not product.stay_ical_token:
        product.stay_ical_token = secrets.token_urlsafe(32)
    return product.stay_ical_token


def ical_url(product: Product) -> str | None:
    if not product.stay_ical_token:
        return None
    return f"{settings.BACKEND_URL.rstrip('/')}/public/stays/ical/{product.stay_ical_token}.ics"

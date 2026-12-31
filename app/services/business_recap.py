"""The owner's evening recap (and a Monday catch-up for weeks without one).

Only sent when there is something worth reading: money in or out, new orders, or things that
need the owner (overdue invoices, payments to confirm, orders waiting for an invoice, and
tomorrow's bookings, stays or job cards). Quiet days are skipped so the email stays worth
opening and the sending domain keeps its reputation for invoices and receipts.

Facts are gathered with a handful of grouped queries per batch of owners; the few detail
queries (names for the "Needs you" list) only run for owners who will actually get a recap.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import jwt
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import and_, case, exists, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import ALGORITHM
from app.models.job_models import JobCard
from app.models.models import Customer, Invoice, StorefrontRequest, User
from app.models.stay_models import StayBooking
from app.models.team_models import TeamMember
from app.services.analytics_service import exclude_abandoned_storefront
from app.utils.currency_fmt import fmt_money

logger = logging.getLogger(__name__)

LAGOS = dt.timezone(dt.timedelta(hours=1), "WAT")  # Lagos has no DST.
UTC = dt.UTC
Period = Literal["day", "week"]

MAX_NEEDS_YOU = 3
BATCH = 500
# Days with nothing new (only the same open items as before) are sent at most this often.
STALE_REPEAT = dt.timedelta(days=3)
# Accounts with no recent activity or sign-in don't get the weekly catch-up.
DORMANT_AFTER = dt.timedelta(days=60)
UNSUBSCRIBE_AUDIENCE = "daily-recap-unsubscribe"
WORKING_JOB_STATUSES = ("received", "diagnosing", "awaiting_approval", "in_progress")
_INVOICE_KINDS = {"overdue", "overdue_more", "confirm"}

_templates = Environment(
    loader=FileSystemLoader(str(Path(__file__).resolve().parents[2] / "templates" / "email")),
    autoescape=select_autoescape(["html", "xml"]),
)


# ── Time windows ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Window:
    period: Period
    today: dt.date  # Lagos day the recap is about (daily) or is sent on (weekly)
    start: dt.datetime  # activity window [start, end) in UTC
    end: dt.datetime
    prev_start: dt.datetime  # comparison window [prev_start, start)
    today_start: dt.datetime  # overdue means due before this
    ahead_from: dt.date  # schedule window [ahead_from, ahead_to)
    ahead_to: dt.date

    @property
    def ahead_start(self) -> dt.datetime:
        return _lagos_midnight(self.ahead_from)

    @property
    def ahead_end(self) -> dt.datetime:
        return _lagos_midnight(self.ahead_to)

    @property
    def ahead_word(self) -> str:
        return "tomorrow" if self.period == "day" else "this week"

    @property
    def prev_word(self) -> str:
        return "yesterday" if self.period == "day" else "last week"


def _lagos_midnight(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.min, LAGOS).astimezone(UTC)


def window(period: Period, now: dt.datetime) -> Window:
    today = now.astimezone(LAGOS).date()
    today_start = _lagos_midnight(today)
    if period == "day":
        return Window(
            "day",
            today,
            today_start,
            today_start + dt.timedelta(days=1),
            today_start - dt.timedelta(days=1),
            today_start,
            today + dt.timedelta(days=1),
            today + dt.timedelta(days=2),
        )
    start = today_start - dt.timedelta(days=7)
    return Window(
        "week",
        today,
        start,
        today_start,
        start - dt.timedelta(days=7),
        today_start,
        today,
        today + dt.timedelta(days=7),
    )


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ── Bulk facts ───────────────────────────────────────────────────────


@dataclass
class Facts:
    cash_in: float = 0.0
    cash_prev: float = 0.0
    spent: float = 0.0
    outstanding: float = 0.0
    overdue: int = 0
    newly_overdue: int = 0
    awaiting: int = 0
    pending_requests: int = 0
    new_orders: int = 0
    new_bookings: int = 0
    bookings_ahead: int = 0
    orders_ahead: int = 0
    stays_ahead: int = 0
    jobs_ahead: int = 0

    @property
    def activity(self) -> bool:
        return bool(self.cash_in or self.spent or self.new_orders or self.new_bookings)

    @property
    def ahead(self) -> int:
        return self.bookings_ahead + self.orders_ahead + self.stays_ahead + self.jobs_ahead

    @property
    def open_items(self) -> bool:
        return bool(self.overdue or self.awaiting or self.pending_requests)

    @property
    def anything(self) -> bool:
        return self.activity or self.open_items or bool(self.ahead)

    @property
    def fresh(self) -> bool:
        """Something changed since the last recap (not only the same open items)."""
        return self.activity or bool(self.ahead or self.newly_overdue)


def _amount(rate: Decimal):
    """Native invoice amounts in naira, matching the dashboard's cash position."""
    if rate == 1:
        return Invoice.reporting_amount()
    return case((Invoice.currency == "USD", Invoice.reporting_amount() * rate), else_=Invoice.reporting_amount())


def _usd_rate(db: Session, owner_ids: list[int]) -> Decimal:
    if not db.query(Invoice.id).filter(Invoice.issuer_id.in_(owner_ids), Invoice.currency == "USD").first():
        return Decimal("1")
    from app.services.analytics_service import get_conversion_rate

    rate = get_conversion_rate("USD")
    if not rate.is_finite() or rate <= 0:
        raise ValueError("A valid exchange rate is required for recap totals")
    return rate


def _bookings_ahead(win: Window):
    req = StorefrontRequest
    return [
        req.duration_minutes.isnot(None),
        req.needed_by >= win.ahead_start,
        req.needed_by < win.ahead_end,
        req.status.in_(("pending", "invoiced")),
        req.appt_cancelled_at.is_(None),
        req.appt_no_show_at.is_(None),
        func.coalesce(req.fulfilment_status, "").notin_(("completed", "cancelled")),
    ]


def _orders_ahead(win: Window):
    req = StorefrontRequest
    return [
        req.duration_minutes.is_(None),
        req.needed_by >= win.ahead_start,
        req.needed_by < win.ahead_end,
        req.status == "invoiced",
        func.coalesce(req.fulfilment_status, "").notin_(("completed", "cancelled")),
        ~exists().where(StayBooking.request_id == req.id),
    ]


def _stays_ahead(win: Window):
    return [StayBooking.status == "active", StayBooking.check_in >= win.ahead_from, StayBooking.check_in < win.ahead_to]


def _jobs_ahead(win: Window):
    return [
        JobCard.status.in_(WORKING_JOB_STATUSES),
        JobCard.promised_date >= win.ahead_from,
        JobCard.promised_date < win.ahead_to,
    ]


def _overdue_filters(win: Window):
    return [
        Invoice.invoice_type == "revenue",
        Invoice.status == "pending",
        Invoice.due_date.isnot(None),
        Invoice.due_date < win.today_start,
        exclude_abandoned_storefront(),
    ]


def collect_facts(db: Session, owner_ids: list[int], win: Window) -> dict[int, Facts]:
    """One grouped query per fact family for the whole batch of owners."""
    facts = {owner_id: Facts() for owner_id in owner_ids}
    if not owner_ids:
        return facts
    amount = _amount(_usd_rate(db, owner_ids))
    ids = Invoice.issuer_id.in_(owner_ids)

    in_window = Invoice.paid_at >= win.start
    for owner_id, now_sum, prev_sum in (
        db.query(
            Invoice.issuer_id,
            func.coalesce(func.sum(case((in_window, amount), else_=0)), 0),
            func.coalesce(func.sum(case((in_window, 0), else_=amount)), 0),
        )
        .filter(
            ids,
            Invoice.invoice_type == "revenue",
            Invoice.status == "paid",
            exclude_abandoned_storefront(),
            Invoice.paid_at >= win.prev_start,
            Invoice.paid_at < win.end,
        )
        .group_by(Invoice.issuer_id)
    ):
        facts[owner_id].cash_in, facts[owner_id].cash_prev = float(now_sum), float(prev_sum)

    for owner_id, spent in (
        db.query(Invoice.issuer_id, func.coalesce(func.sum(amount), 0))
        .filter(
            ids,
            Invoice.invoice_type == "expense",
            Invoice.status == "paid",
            Invoice.created_at >= win.start,
            Invoice.created_at < win.end,
        )
        .group_by(Invoice.issuer_id)
    ):
        facts[owner_id].spent = float(spent)

    overdue = and_(*_overdue_filters(win))
    newly = and_(overdue, Invoice.due_date >= win.today_start - dt.timedelta(days=1))
    for owner_id, outstanding, overdue_n, newly_n, awaiting_n in (
        db.query(
            Invoice.issuer_id,
            func.coalesce(func.sum(amount), 0),
            func.count(case((overdue, 1))),
            func.count(case((newly, 1))),
            func.count(case((Invoice.status == "awaiting_confirmation", 1))),
        )
        .filter(
            ids,
            Invoice.invoice_type == "revenue",
            Invoice.status.in_(("pending", "awaiting_confirmation")),
            exclude_abandoned_storefront(),
        )
        .group_by(Invoice.issuer_id)
    ):
        f = facts[owner_id]
        f.outstanding, f.overdue, f.newly_overdue, f.awaiting = float(outstanding), overdue_n, newly_n, awaiting_n

    req = StorefrontRequest
    created = and_(req.created_at >= win.start, req.created_at < win.end, req.source == "store")
    for owner_id, pending_n, orders_n, bookings_n in (
        db.query(
            req.user_id,
            func.count(case((req.status == "pending", 1))),
            func.count(case((and_(created, req.duration_minutes.is_(None)), 1))),
            func.count(case((and_(created, req.duration_minutes.isnot(None)), 1))),
        )
        .filter(req.user_id.in_(owner_ids), or_(req.status == "pending", created))
        .group_by(req.user_id)
    ):
        facts[owner_id].pending_requests, facts[owner_id].new_orders, facts[owner_id].new_bookings = (
            pending_n,
            orders_n,
            bookings_n,
        )

    for column, model, filters, attr in (
        (req.user_id, req, _bookings_ahead(win), "bookings_ahead"),
        (req.user_id, req, _orders_ahead(win), "orders_ahead"),
        (StayBooking.user_id, StayBooking, _stays_ahead(win), "stays_ahead"),
        (JobCard.user_id, JobCard, _jobs_ahead(win), "jobs_ahead"),
    ):
        for owner_id, count in (
            db.query(column, func.count(model.id)).filter(column.in_(owner_ids), *filters).group_by(column)
        ):
            setattr(facts[owner_id], attr, count)
    return facts


# ── Recap content ────────────────────────────────────────────────────


@dataclass(frozen=True)
class Item:
    rank: int
    kind: str
    title: str
    detail: str
    url: str
    cta: str
    subject: str


@dataclass
class Recap:
    period: Period
    first_name: str
    business_name: str
    currency: str
    cash_in: float
    cash_prev: float
    spent: float
    new_orders: int
    new_bookings: int
    items: list[Item] = field(default_factory=list)
    store_url: str | None = None
    date_label: str = ""
    win: Window | None = None

    @property
    def kept(self) -> float:
        return self.cash_in - self.spent

    @property
    def needs_you(self) -> list[Item]:
        return select_needs_you(self.items)

    @property
    def more_count(self) -> int:
        return max(0, len(self.items) - MAX_NEEDS_YOU)

    @property
    def quiet(self) -> bool:
        """No sales in the window: show the store-link nudge."""
        return self.cash_in <= 0

    @property
    def has_content(self) -> bool:
        return bool(self.cash_in or self.spent or self.new_orders or self.new_bookings or self.items)


def select_needs_you(items: Iterable[Item]) -> list[Item]:
    return sorted(items, key=lambda item: item.rank)[:MAX_NEEDS_YOU]


def money(amount: float | Decimal, currency: str = "NGN", *, convert: bool = True) -> str:
    return fmt_money(amount, currency, decimals=currency == "USD", convert=convert)


def clean(text: str | None, fallback: str = "", limit: int = 40) -> str:
    """Single-line, trimmed user text (customer names end up in subject lines)."""
    value = " ".join((text or "").split())
    if len(value) > limit:
        value = value[: limit - 1].rstrip() + "…"
    return value or fallback


def first_name(user: User) -> str:
    for candidate in (user.name, user.business_name):
        name = clean(candidate, limit=30)
        if name and "@" not in name:
            return name.split()[0]
    return "there"


def _plural(count: int, word: str, plural: str | None = None) -> str:
    return f"{count} {word if count == 1 else (plural or word + 's')}"


def _days(count: int) -> str:
    return _plural(count, "day")


def app_url(path: str) -> str:
    return f"{(settings.FRONTEND_URL or 'https://suoops.com').rstrip('/')}{path}"


def store_url(user: User) -> str | None:
    if user.storefront_visible and user.storefront_slug:
        return app_url(f"/store/{quote(user.storefront_slug)}")
    return None


def _invoice_path(invoice: Invoice) -> str:
    return f"/dashboard/invoices/{quote(invoice.invoice_id, safe='')}"


def _balance(invoice: Invoice) -> Decimal:
    return Decimal(invoice.amount or 0) - Decimal(invoice.amount_paid or 0)


def _when(value: dt.datetime, win: Window) -> str:
    local = _aware(value).astimezone(LAGOS)
    clock = local.strftime("%I:%M %p").lstrip("0")
    return clock if win.period == "day" else f"{local.strftime('%a')} {clock}"


def build_items(db: Session, user: User, facts: Facts, win: Window) -> list[Item]:
    """Every actionable thing for this owner, most urgent first (callers show the top three)."""
    items: list[Item] = []
    owner_id = user.id
    ahead = win.ahead_word

    if facts.awaiting:
        rows = (
            db.query(Invoice, Customer.name)
            .join(Customer, Customer.id == Invoice.customer_id)
            .filter(
                Invoice.issuer_id == owner_id,
                Invoice.invoice_type == "revenue",
                Invoice.status == "awaiting_confirmation",
            )
            .order_by(Invoice.amount.desc(), Invoice.id)
            .limit(2)
            .all()
        )
        if facts.awaiting == 1 and rows:
            invoice, name = rows[0]
            name, amount = clean(name, "A customer"), money(_balance(invoice), invoice.currency, convert=False)
            items.append(
                Item(
                    10,
                    "confirm",
                    f"{name} says they’ve paid {amount}",
                    f"Check your bank, then confirm · {invoice.invoice_id}",
                    app_url(_invoice_path(invoice)),
                    "Confirm payment",
                    f"{name} says they’ve paid {amount}",
                )
            )
        elif facts.awaiting:
            items.append(
                Item(
                    10,
                    "confirm",
                    f"{facts.awaiting} customers say they’ve paid",
                    "Check your bank, then confirm each one",
                    app_url("/dashboard/invoices?status=awaiting_confirmation"),
                    "Confirm payments",
                    f"{facts.awaiting} customers say they’ve paid",
                )
            )

    if facts.pending_requests:
        req = StorefrontRequest
        rows = (
            db.query(req.customer_name, req.amount, req.duration_minutes)
            .filter(req.user_id == owner_id, req.status == "pending")
            .order_by(req.created_at.desc(), req.id.desc())
            .limit(3)
            .all()
        )
        url = app_url("/dashboard/storefront/orders")
        if facts.pending_requests == 1 and rows:
            name, amount, duration = rows[0]
            name = clean(name, "A customer")
            what = "booking" if duration else "order"
            price = f" ({money(amount)})" if amount else ""
            items.append(
                Item(
                    20,
                    "orders",
                    f"{name} sent a {what} request{price}",
                    "Waiting for you to send the invoice",
                    url,
                    f"Review {what}",
                    f"{name}’s {what} is waiting for you",
                )
            )
        else:
            names = [clean(name, "A customer", 20) for name, *_ in rows[:2]]
            others = facts.pending_requests - len(names)
            detail = "From " + (", ".join(names) if not others else f"{', '.join(names)} and {others} more")
            items.append(
                Item(
                    20,
                    "orders",
                    f"{facts.pending_requests} new orders waiting",
                    detail + " · send the invoices",
                    url,
                    "Review orders",
                    f"{facts.pending_requests} new orders waiting",
                )
            )

    if facts.overdue:
        rows = (
            db.query(Invoice, Customer.name)
            .join(Customer, Customer.id == Invoice.customer_id)
            .filter(Invoice.issuer_id == owner_id, *_overdue_filters(win))
            .order_by((Invoice.amount - func.coalesce(Invoice.amount_paid, 0)).desc(), Invoice.due_date, Invoice.id)
            .limit(1)
            .all()
        )
        if rows:
            invoice, name = rows[0]
            name, amount = clean(name, "A customer"), money(_balance(invoice), invoice.currency, convert=False)
            late = max(1, (win.today - _aware(invoice.due_date).astimezone(LAGOS).date()).days)
            items.append(
                Item(
                    30,
                    "overdue",
                    f"{name} owes you {amount}",
                    f"{_days(late)} overdue · {invoice.invoice_id}",
                    app_url(_invoice_path(invoice)),
                    "Send reminder",
                    f"{name} owes you {amount} ({_days(late)} overdue)",
                )
            )
        if facts.overdue > 1:
            more = facts.overdue - 1
            items.append(
                Item(
                    60,
                    "overdue_more",
                    f"{_plural(more, 'more overdue invoice')}",
                    "Send reminders from Collections",
                    app_url("/dashboard/collections"),
                    "Open Collections",
                    f"{_plural(facts.overdue, 'overdue invoice')}",
                )
            )

    req = StorefrontRequest
    if facts.bookings_ahead:
        first = (
            db.query(req.customer_name, req.needed_by)
            .filter(req.user_id == owner_id, *_bookings_ahead(win))
            .order_by(req.needed_by)
            .first()
        )
        name, at = (clean(first[0], "A customer"), _when(first[1], win)) if first else ("A customer", "")
        url = app_url("/dashboard/storefront/orders")
        if facts.bookings_ahead == 1:
            items.append(
                Item(
                    40,
                    "bookings",
                    f"{name} is booked {ahead}",
                    f"At {at}" if at else "See your schedule",
                    url,
                    "See schedule",
                    f"{name} is booked {ahead}",
                )
            )
        else:
            items.append(
                Item(
                    40,
                    "bookings",
                    f"{facts.bookings_ahead} bookings {ahead}",
                    f"First: {name} at {at}",
                    url,
                    "See schedule",
                    f"{facts.bookings_ahead} bookings {ahead}",
                )
            )

    if facts.stays_ahead:
        first = (
            db.query(StayBooking.id, req.customer_name, StayBooking.check_in, StayBooking.check_out)
            .outerjoin(req, req.id == StayBooking.request_id)
            .filter(StayBooking.user_id == owner_id, *_stays_ahead(win))
            .order_by(StayBooking.check_in, StayBooking.id)
            .first()
        )
        if facts.stays_ahead == 1 and first:
            booking_id, name, check_in, check_out = first
            name = clean(name, "A guest")
            nights = max(1, (check_out - check_in).days)
            items.append(
                Item(
                    41,
                    "stays",
                    f"{name} checks in {ahead}",
                    f"{_plural(nights, 'night')} · get the room ready",
                    app_url(f"/dashboard/stays/bookings/{booking_id}"),
                    "Open booking",
                    f"{name} checks in {ahead}",
                )
            )
        else:
            desk = "/dashboard/stays/front-desk" if user.business_niche == "hotel" else "/dashboard/stays"
            items.append(
                Item(
                    41,
                    "stays",
                    f"{facts.stays_ahead} check-ins {ahead}",
                    f"First: {clean(first[1], 'a guest')}" if first else "Get the rooms ready",
                    app_url(desk),
                    "Open stays",
                    f"{facts.stays_ahead} check-ins {ahead}",
                )
            )

    if facts.jobs_ahead:
        first = (
            db.query(JobCard.id, JobCard.customer_name, JobCard.item_description)
            .filter(JobCard.user_id == owner_id, *_jobs_ahead(win))
            .order_by(JobCard.promised_date, JobCard.id)
            .first()
        )
        if facts.jobs_ahead == 1 and first:
            job_id, name, item = first
            name = clean(name, "A customer")
            items.append(
                Item(
                    42,
                    "jobs",
                    f"{name}’s {clean(item, 'job', 30)} is promised {ahead}",
                    "Make sure it’s ready",
                    app_url(f"/dashboard/jobs/{job_id}"),
                    "Open job",
                    f"{name}’s job is promised {ahead}",
                )
            )
        else:
            detail = f"First: {clean(first[1], 'a customer')} · {clean(first[2], 'job', 30)}" if first else ""
            items.append(
                Item(
                    42,
                    "jobs",
                    f"{facts.jobs_ahead} jobs promised {ahead}",
                    detail or "Check what’s still in progress",
                    app_url("/dashboard/jobs"),
                    "Open job cards",
                    f"{facts.jobs_ahead} jobs promised {ahead}",
                )
            )

    if facts.orders_ahead:
        first = (
            db.query(req.customer_name)
            .filter(req.user_id == owner_id, *_orders_ahead(win))
            .order_by(req.needed_by)
            .first()
        )
        name = clean(first[0], "A customer") if first else "A customer"
        title = (
            f"{name}’s order is due {ahead}" if facts.orders_ahead == 1 else f"{facts.orders_ahead} orders due {ahead}"
        )
        items.append(
            Item(
                43,
                "orders_due",
                title,
                "Prepare and update the customer",
                app_url("/dashboard/storefront/orders"),
                "Open orders",
                title,
            )
        )
    return items


def _short_date(day: dt.date) -> str:
    return f"{day.day} {day.strftime('%b')}"


def build_recap(db: Session, user: User, facts: Facts, win: Window, currency: str | None = None) -> Recap:
    local = win.today if win.period == "day" else win.today - dt.timedelta(days=7)
    label = (
        f"{win.today.strftime('%A')}, {win.today.day} {win.today.strftime('%B')}"
        if win.period == "day"
        else f"{_short_date(local)} – {_short_date(win.today - dt.timedelta(days=1))}"
    )
    return Recap(
        period=win.period,
        first_name=first_name(user),
        business_name=clean(user.business_name or user.name, "your business", 60),
        currency=currency or user.preferred_currency or "NGN",
        cash_in=facts.cash_in,
        cash_prev=facts.cash_prev,
        spent=facts.spent,
        new_orders=facts.new_orders,
        new_bookings=facts.new_bookings,
        items=build_items(db, user, facts, win),
        store_url=store_url(user),
        date_label=label,
        win=win,
    )


# ── Words ────────────────────────────────────────────────────────────


def comparison(recap: Recap) -> str | None:
    if not recap.cash_in:
        return None
    word = "yesterday" if recap.period == "day" else "last week"
    delta = recap.cash_in - recap.cash_prev
    if delta > 0:
        return f"↑ {money(delta, recap.currency)} vs {word}"
    if delta < 0:
        return f"↓ {money(-delta, recap.currency)} vs {word}"
    return f"Same as {word}"


def _orders_phrase(recap: Recap) -> str | None:
    parts = []
    if recap.new_orders:
        parts.append(_plural(recap.new_orders, "new order"))
    if recap.new_bookings:
        parts.append(_plural(recap.new_bookings, "new booking"))
    return " and ".join(parts) or None


def subject(recap: Recap) -> str:
    """Lead with the most valuable fact; no emoji, no boilerplate."""
    when = "today" if recap.period == "day" else "this week"
    lead_items = recap.needs_you
    parts: list[str] = []
    if recap.cash_in > 0:
        parts.append(f"{money(recap.cash_in, recap.currency)} came in {when}")
    if lead_items:
        if parts:
            count = len(recap.items)
            if count == 1:
                parts.append(lead_items[0].subject)
            else:
                noun = "invoices" if {item.kind for item in recap.items} <= _INVOICE_KINDS else "things"
                parts.append(f"{count} {noun} need you")
        else:
            parts.append(lead_items[0].subject)
            if len(recap.items) > 1:
                parts.append(f"+{len(recap.items) - 1} more")
    if not parts:
        orders = _orders_phrase(recap)
        if orders:
            parts.append(f"{orders} {when}")
        elif recap.spent:
            parts.append(f"You spent {money(recap.spent, recap.currency)} {when}")
    text = " · ".join(parts) or ("Your day at a glance" if recap.period == "day" else "Your week at a glance")
    if recap.period == "week" and not text.startswith("Your week"):
        text = f"Your week: {text}"
    return text if len(text) <= 90 else text[:89].rstrip() + "…"


def greeting(recap: Recap) -> str:
    return f"Good {'evening' if recap.period == 'day' else 'morning'}, {recap.first_name}"


def preheader(recap: Recap) -> str:
    """Inbox preview line: complements the subject instead of repeating it."""
    bits = [item.title for item in recap.needs_you[:2]]
    if recap.spent:
        bits.append(f"Kept {money(recap.kept, recap.currency)} after {money(recap.spent, recap.currency)} spent")
    elif recap.quiet and recap.store_url:
        bits.append("Share your store link to get orders")
    span = "today" if recap.period == "day" else "this week"
    return " · ".join(bits) or f"Here’s how {span} went at {recap.business_name}"


def share_text(recap: Recap) -> str:
    return f"Order from {recap.business_name} here: {recap.store_url}"


def whatsapp_share_url(recap: Recap) -> str | None:
    return f"https://wa.me/?text={quote(share_text(recap))}" if recap.store_url else None


def _short(url: str) -> str:
    return url.split("://", 1)[-1]


def plain_text(recap: Recap, *, settings_url: str, unsubscribe_url: str | None) -> str:
    when = "Today" if recap.period == "day" else "Last 7 days"
    lines = [f"{greeting(recap)},", ""]
    lines.append(
        f"Here’s how today went at {recap.business_name}."
        if recap.period == "day"
        else f"Here’s your week at {recap.business_name} ({recap.date_label})."
    )
    lines += ["", when.upper()]
    if not recap.cash_in and not recap.spent:
        lines.append(f"No money in or out {'today' if recap.period == 'day' else 'this week'}")
    else:
        cash = f"Cash in: {money(recap.cash_in, recap.currency)}"
        change = comparison(recap)
        lines.append(f"{cash} ({change})" if change else cash)
        lines.append(f"Spent:   {money(recap.spent, recap.currency)}")
        lines.append(f"Kept:    {money(recap.kept, recap.currency)}")
    orders = _orders_phrase(recap)
    if orders:
        lines.append(orders[0].upper() + orders[1:])
    if recap.needs_you:
        lines += ["", "NEEDS YOU"]
        for number, item in enumerate(recap.needs_you, 1):
            lines.append(f"{number}. {item.title} — {item.detail}")
            lines.append(f"   {item.cta}: {item.url}")
        if recap.more_count:
            lines.append(f"+{recap.more_count} more on your dashboard: {app_url('/dashboard')}")
    if recap.quiet:
        lines.append("")
        if recap.store_url:
            when_word = "today" if recap.period == "day" else "this week"
            lines.append(f"No sales yet {when_word}? Share your store link: {recap.store_url}")
        else:
            lines.append(f"Turn on your store link so customers can order any time: {app_url('/dashboard/storefront')}")
    lines += [
        "",
        f"Open your dashboard: {app_url('/dashboard')}",
        "",
        "—",
        "SuoOps · Your store link, invoices & payments",
    ]
    lines.append("Sent only when something happened or needs you.")
    lines.append(f"Email settings: {settings_url}")
    if unsubscribe_url:
        lines.append(f"Unsubscribe: {unsubscribe_url}")
    return "\n".join(lines)


def render_html(recap: Recap, *, settings_url: str, unsubscribe_url: str | None) -> str:
    return _templates.get_template("daily_recap.html").render(
        recap=recap,
        greeting=greeting(recap),
        preheader=preheader(recap),
        comparison=comparison(recap),
        comparison_up=recap.cash_in >= recap.cash_prev,
        orders_phrase=_orders_phrase(recap),
        cash_in=money(recap.cash_in, recap.currency),
        spent=money(recap.spent, recap.currency),
        kept=money(recap.kept, recap.currency),
        kept_negative=recap.kept < 0,
        no_money=not recap.cash_in and not recap.spent,
        needs_you=recap.needs_you,
        more_count=recap.more_count,
        store_url=recap.store_url,
        store_label=_short(recap.store_url) if recap.store_url else None,
        share_url=whatsapp_share_url(recap),
        setup_store_url=app_url("/dashboard/storefront"),
        dashboard_url=app_url("/dashboard"),
        settings_url=settings_url,
        unsubscribe_url=unsubscribe_url,
    )


def whatsapp_text(recap: Recap) -> str:
    """Plain WhatsApp version (inside the 24-hour window) with the same content as the email."""
    when = "Today" if recap.period == "day" else "Last 7 days"
    lines = [
        f"*{greeting(recap)}* — here’s {'today' if recap.period == 'day' else 'your week'} at {recap.business_name}",
        "",
    ]
    lines.append(f"*{when}*")
    if not recap.cash_in and not recap.spent:
        lines.append(f"No money in or out {'today' if recap.period == 'day' else 'this week'}")
    else:
        cash = f"Cash in: {money(recap.cash_in, recap.currency)}"
        change = comparison(recap)
        lines.append(f"{cash} ({change})" if change else cash)
        lines.append(f"Spent: {money(recap.spent, recap.currency)}")
        lines.append(f"Kept: {money(recap.kept, recap.currency)}")
    orders = _orders_phrase(recap)
    if orders:
        lines.append(orders[0].upper() + orders[1:])
    if recap.needs_you:
        lines += ["", "*Needs you*"]
        for number, item in enumerate(recap.needs_you, 1):
            lines.append(f"{number}. {item.title} — {item.detail}")
            lines.append(f"   {_short(item.url)}")
        if recap.more_count:
            lines.append(f"+{recap.more_count} more: {_short(app_url('/dashboard'))}")
    if recap.quiet and recap.store_url:
        lines += ["", f"No sales yet? Share your store link: {recap.store_url}"]
    lines += ["", _short(app_url("/dashboard"))]
    return "\n".join(lines)


# ── Unsubscribe ──────────────────────────────────────────────────────


def unsubscribe_token(user: User, now: dt.datetime | None = None) -> str:
    issued = now or dt.datetime.now(UTC)
    return jwt.encode(
        {
            "sub": str(user.id),
            "email": (user.email or "").strip().lower(),
            "type": "daily_recap_unsubscribe",
            "aud": UNSUBSCRIBE_AUDIENCE,
            "exp": issued + dt.timedelta(days=365),
        },
        settings.JWT_SECRET,
        algorithm=ALGORITHM,
    )


def unsubscribe_url(user: User, now: dt.datetime | None = None) -> str:
    base = (settings.BACKEND_URL or "https://api.suoops.com").rstrip("/")
    return f"{base}/public/email/daily-recap/unsubscribe?token={unsubscribe_token(user, now)}"


def settings_url() -> str:
    return app_url("/dashboard/settings#notifications")


def unsubscribe(db: Session, token: str) -> User:
    """Turn the recap off for the token's owner; raises ``ValueError`` for bad or stale links."""
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[ALGORITHM],
            audience=UNSUBSCRIBE_AUDIENCE,
            options={"require": ["sub", "email", "type", "exp", "aud"]},
        )
        if payload["type"] != "daily_recap_unsubscribe":
            raise ValueError("Wrong token purpose")
        user_id = int(payload["sub"])
    except (jwt.InvalidTokenError, ValueError, TypeError) as exc:
        raise ValueError("This unsubscribe link is invalid or expired. Use your email settings instead.") from exc
    user = db.get(User, user_id)
    if user is None or (user.email or "").strip().lower() != payload["email"]:
        raise ValueError("This link no longer matches the account email. Use your email settings instead.")
    user.daily_summary_email_enabled = False
    db.commit()
    return user


# ── Audience + delivery ──────────────────────────────────────────────


def owners_query(db: Session, period: Period, now: dt.datetime):
    """Business owners (never team members) who can be reached and haven't had this recap yet."""
    win = window(period, now)
    query = db.query(User).filter(
        User.daily_summary_email_enabled.is_(True),
        User.account_verified,
        ~User.id.in_(select(TeamMember.user_id)),
        or_(and_(User.email.isnot(None), User.email != ""), User.phone.isnot(None)),
    )
    if period == "day":
        return query.filter(or_(User.recap_last_daily_at.is_(None), User.recap_last_daily_at < win.today_start))
    return query.filter(
        or_(User.recap_last_daily_at.is_(None), User.recap_last_daily_at < now - dt.timedelta(days=7)),
        or_(User.recap_last_weekly_at.is_(None), User.recap_last_weekly_at < now - dt.timedelta(days=6)),
    )


def should_send(user: User, facts: Facts, period: Period, now: dt.datetime) -> bool:
    if not facts.anything:
        return False
    if period == "day":
        last = user.recap_last_daily_at
        return facts.fresh or last is None or _aware(last) <= now - STALE_REPEAT
    if facts.activity:
        return True
    last_login = user.last_login
    return last_login is not None and _aware(last_login) > now - DORMANT_AFTER


def recaps(db: Session, period: Period, now: dt.datetime) -> Iterable[tuple[User, Facts, Recap]]:
    """Owners due a recap, in id-ordered batches (skipped owners are simply not yielded)."""
    win = window(period, now)
    after = 0
    while True:
        users = owners_query(db, period, now).filter(User.id > after).order_by(User.id).limit(BATCH).all()
        if not users:
            return
        after = users[-1].id
        facts = collect_facts(db, [user.id for user in users], win)
        for user in users:
            owner_facts = facts[user.id]
            if not should_send(user, owner_facts, period, now):
                continue
            recap = build_recap(db, user, owner_facts, win)
            if recap.has_content:
                yield user, owner_facts, recap


def send_email(user: User, recap: Recap, now: dt.datetime | None = None) -> bool:
    """Send the recap email; ``EmailOutcomeUnknown`` propagates so callers never double-send."""
    from app.utils.smtp import send_email_with_fallback

    if not user.email:
        return False
    link = unsubscribe_url(user, now)
    prefs = settings_url()
    return send_email_with_fallback(
        user.email,
        subject(recap),
        render_html(recap, settings_url=prefs, unsubscribe_url=link),
        plain_text(recap, settings_url=prefs, unsubscribe_url=link),
        unsubscribe_url=link,
        from_name="SuoOps",
    )

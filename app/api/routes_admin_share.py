"""Public-safe platform numbers for SuoOps social media share images.

Periods follow Lagos calendar time. Every number excludes test and flagged
accounts, and SuoOps' own earnings are never returned.
"""

from __future__ import annotations

import datetime as dt
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.api.rate_limit import limiter
from app.api.routes_admin import _cap_amount, _exclude_users, _money_excluded_user_ids, _reviewed_payments
from app.api.routes_admin_auth import get_current_admin
from app.core.audit import log_audit_event
from app.db.session import get_db
from app.models.models import Invoice, StorefrontRequest, User

router = APIRouter(prefix="/admin/metrics", tags=["admin"])

LAGOS = ZoneInfo("Africa/Lagos")
Period = Literal["week", "month", "half", "year"]
Which = Literal["last", "current"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"]


def _period_start(period: Period, day: dt.date) -> dt.date:
    if period == "week":
        return day - dt.timedelta(days=day.weekday())
    if period == "month":
        return day.replace(day=1)
    if period == "half":
        return day.replace(month=1 if day.month <= 6 else 7, day=1)
    return day.replace(month=1, day=1)


def _next_start(period: Period, start: dt.date) -> dt.date:
    if period == "week":
        return start + dt.timedelta(days=7)
    months = {"month": 1, "half": 6, "year": 12}[period]
    index = start.month - 1 + months
    return dt.date(start.year + index // 12, index % 12 + 1, 1)


def _label(period: Period, start: dt.date, last_day: dt.date) -> tuple[str, str]:
    """(title, date range) e.g. ("November 2026", "1 – 30 Nov 2026")."""
    if period == "week":
        same_month = start.month == last_day.month
        first = f"{start.day}" if same_month else f"{start.day} {_MONTHS[start.month - 1][:3]}"
        if start.year != last_day.year:
            first += f" {start.year}"
        title = f"Week of {first} – {last_day.day} {_MONTHS[last_day.month - 1][:3]} {last_day.year}"
        return title, title.removeprefix("Week of ")
    first, last = _MONTHS[start.month - 1][:3], _MONTHS[last_day.month - 1][:3]
    span = f"{start.day} {first} – {last_day.day} {last} {last_day.year}"
    if period == "month":
        return f"{_MONTHS[start.month - 1]} {start.year}", span
    if period == "half":
        return f"{'H1' if start.month == 1 else 'H2'} {start.year}", span
    return str(start.year), span


def share_window(period: Period, which: Which, now: dt.datetime) -> dict:
    today = now.astimezone(LAGOS).date()
    start = _period_start(period, today)
    complete = which == "last"
    if complete:
        start = _period_start(period, start - dt.timedelta(days=1))
    end = _next_start(period, start)
    last_day = (end - dt.timedelta(days=1)) if complete else today
    title, dates = _label(period, start, last_day)

    def utc(day: dt.date) -> dt.datetime:
        return dt.datetime.combine(day, dt.time(), LAGOS).astimezone(dt.timezone.utc)

    return {
        "period": period, "complete": complete, "title": title, "dates": dates,
        "start": utc(start), "end": utc(end) if complete else now.astimezone(dt.timezone.utc),
    }


def share_numbers(db: Session, start: dt.datetime, end: dt.datetime) -> dict:
    excluded = _money_excluded_user_ids(db)

    def scalar(query, user_col, date_col) -> float:
        query = _exclude_users(query.filter(date_col >= start, date_col < end), user_col, excluded)
        return query.scalar() or 0

    def money(query, user_col, date_col) -> float:
        return float(scalar(_cap_amount(query, Invoice.amount), user_col, date_col))

    revenue = Invoice.invoice_type == "revenue"
    paid_revenue = _reviewed_payments(db.query(func.coalesce(func.sum(Invoice.reporting_amount()), 0))).filter(
        revenue, Invoice.status == "paid",
    )
    expense_date = func.coalesce(Invoice.due_date, Invoice.created_at)
    expenses = db.query(func.coalesce(func.sum(Invoice.reporting_amount()), 0)).filter(
        Invoice.invoice_type == "expense", Invoice.status == "paid", Invoice.expense_flag_reason.is_(None),
    )
    receipts = _reviewed_payments(db.query(func.count(Invoice.id))).filter(revenue, Invoice.status == "paid")
    total = _exclude_users(db.query(func.count(User.id)).filter(User.created_at < end), User.id, excluded)
    return {
        "new_businesses": int(scalar(db.query(func.count(User.id)), User.id, User.created_at)),
        "total_businesses": int(total.scalar() or 0),
        "active_businesses": int(scalar(
            db.query(func.count(func.distinct(Invoice.issuer_id))).filter(revenue),
            Invoice.issuer_id, Invoice.created_at,
        )),
        "invoices": int(scalar(
            db.query(func.count(Invoice.id)).filter(revenue), Invoice.issuer_id, Invoice.created_at,
        )),
        "paid_value": money(paid_revenue, Invoice.issuer_id, Invoice.paid_at),
        "storefront_orders": int(
            scalar(
                db.query(func.count(StorefrontRequest.id)), StorefrontRequest.user_id, StorefrontRequest.created_at,
            )
            # Online checkouts create an invoice up front; only paid ones are real orders.
            + scalar(
                _reviewed_payments(db.query(func.count(Invoice.id))).filter(
                    revenue, Invoice.channel == "storefront", Invoice.status == "paid",
                ),
                Invoice.issuer_id, Invoice.paid_at,
            )
        ),
        "expenses_tracked": money(expenses, Invoice.issuer_id, expense_date),
        "receipts": int(scalar(receipts, Invoice.issuer_id, Invoice.paid_at)),
    }


@router.get("/share")
@limiter.limit("30/minute")
def get_share_metrics(
    request: Request,
    period: Period = Query("month"),
    which: Which = Query("last"),
    db: Session = Depends(get_db),
    admin_user=Depends(get_current_admin),
) -> dict:
    """Numbers for a branded week/month/half-year/year closing image."""
    log_audit_event("admin.metrics.share", user_id=admin_user.id, period=period, which=which)
    window = share_window(period, which, dt.datetime.now(dt.timezone.utc))
    numbers = share_numbers(db, window["start"], window["end"])
    return {**window, "start": window["start"].isoformat(), "end": window["end"].isoformat(), "metrics": numbers}

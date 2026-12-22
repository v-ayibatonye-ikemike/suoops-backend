"""A business's own numbers for its "share your results" images.

Read-only and computed from SuoOps records, so a business can't inflate what it
posts. Only customer-facing results are returned: no expenses, profit or fees.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Invoice, StorefrontRequest


def _reviewed(query):
    return query.filter(or_(Invoice.payment_review_status.is_(None), Invoice.payment_review_status == "approved"))


def business_share_numbers(db: Session, owner_id: int, start: dt.datetime, end: dt.datetime) -> dict:
    revenue = (Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
    created = (Invoice.created_at >= start, Invoice.created_at < end)
    paid = (Invoice.status == "paid", Invoice.paid_at >= start, Invoice.paid_at < end)
    accepted = db.query(StorefrontRequest).filter(
        StorefrontRequest.user_id == owner_id, StorefrontRequest.status == "invoiced",
        StorefrontRequest.created_at >= start, StorefrontRequest.created_at < end,
    )
    linked = db.query(StorefrontRequest.invoice_id).filter(
        StorefrontRequest.user_id == owner_id, StorefrontRequest.invoice_id.isnot(None),
    )
    # Online checkouts create an invoice without a request; count only paid ones.
    online = _reviewed(db.query(func.count(Invoice.id))).filter(
        *revenue, *paid, Invoice.channel == "storefront", Invoice.id.notin_(linked),
    ).scalar() or 0
    bookings = accepted.filter(StorefrontRequest.duration_minutes.isnot(None)).count()
    return {
        "paid_value": float(_reviewed(db.query(func.coalesce(func.sum(Invoice.reporting_amount()), 0))).filter(
            *revenue, *paid,
        ).scalar() or 0),
        "invoices": db.query(func.count(Invoice.id)).filter(*revenue, *created).scalar() or 0,
        "customers": db.query(func.count(func.distinct(Invoice.customer_id))).filter(*revenue, *created).scalar() or 0,
        "orders": accepted.count() - bookings + online,
        "bookings": bookings,
        "receipts": _reviewed(db.query(func.count(Invoice.id))).filter(*revenue, *paid).scalar() or 0,
    }


def store_url(user) -> str | None:
    slug = getattr(user, "storefront_slug", None)
    return f"{(settings.FRONTEND_URL or 'https://suoops.com').rstrip('/')}/store/{slug}" if slug else None

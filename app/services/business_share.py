"""A business's own numbers for its "share your results" images.

Read-only and computed from SuoOps records, so a business can't inflate what it
posts. Only customer-facing results are returned: no expenses, profit or fees.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import logging
from collections import Counter

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Invoice, StorefrontRequest

logger = logging.getLogger(__name__)


def _reviewed(query):
    return query.filter(or_(Invoice.payment_review_status.is_(None), Invoice.payment_review_status == "approved"))


def business_share_numbers(db: Session, owner_id: int, start: dt.datetime, end: dt.datetime) -> dict:
    revenue = (Invoice.issuer_id == owner_id, Invoice.invoice_type == "revenue")
    created = (Invoice.created_at >= start, Invoice.created_at < end)
    paid = (Invoice.status == "paid", Invoice.paid_at >= start, Invoice.paid_at < end)
    accepted = db.query(StorefrontRequest).filter(
        StorefrontRequest.user_id == owner_id, StorefrontRequest.status == "invoiced",
        StorefrontRequest.source != "merchant",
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


def _dominant_colour(image) -> str | None:
    """Most common clearly coloured pixel group, ignoring white, black, grey and transparency."""
    groups: Counter[tuple[int, int, int]] = Counter()
    totals: dict[tuple[int, int, int], list[int]] = {}
    for r, g, b, a in image.resize((48, 48)).getdata():
        if a < 200 or max(r, g, b) - min(r, g, b) < 40 or min(r, g, b) > 225 or max(r, g, b) < 30:
            continue
        key = (r // 32, g // 32, b // 32)
        groups[key] += 1
        total = totals.setdefault(key, [0, 0, 0])
        total[0] += r
        total[1] += g
        total[2] += b
    if not groups:
        return None
    key, count = groups.most_common(1)[0]
    return "#" + "".join(f"{round(c / count):02x}" for c in totals[key])


def brand_assets(logo_url: str | None) -> tuple[str | None, str | None]:
    """(logo as a small PNG data URL, brand colour from the logo). Inline so the browser canvas stays exportable."""
    if not logo_url:
        return None, None
    try:
        from PIL import Image, ImageOps

        from app.storage.s3_client import s3_client

        key = s3_client.extract_key_from_url(logo_url)
        data = s3_client.download_bytes(key) if key else None
        if not data:
            return None, None
        with Image.open(io.BytesIO(data)) as source:
            image = ImageOps.exif_transpose(source).convert("RGBA")
        image.thumbnail((256, 256))
        out = io.BytesIO()
        image.save(out, "PNG", optimize=True)
        return f"data:image/png;base64,{base64.b64encode(out.getvalue()).decode('ascii')}", _dominant_colour(image)
    except Exception:  # noqa: BLE001 - a missing or broken logo falls back to initials
        logger.warning("Share results logo unavailable")
        return None, None

"""Signup → first payment funnel for a recent signup cohort (admin only)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import and_, case, exists, func, or_
from sqlalchemy.orm import Session

from app.api.routes_admin import _money_excluded_user_ids
from app.api.routes_admin_auth import get_current_admin
from app.db.session import get_db
from app.models.admin_models import AdminUser
from app.models.models import Invoice, User
from app.models.team_models import TeamMember

router = APIRouter(prefix="/admin", tags=["admin"])

STAGES: tuple[tuple[str, str], ...] = (
    ("signed_up", "Signed up"),
    ("verified", "Verified WhatsApp"),
    ("niche_chosen", "Picked business type"),
    ("store_live", "Store link live"),
    ("first_invoice", "Sent first invoice"),
    ("first_paid", "Got first payment"),
)


class FunnelStage(BaseModel):
    key: str
    label: str
    count: int


class FunnelSource(BaseModel):
    source: str
    signed_up: int
    first_invoice: int
    first_paid: int


class FunnelOut(BaseModel):
    window_days: int
    stages: list[FunnelStage]
    by_source: list[FunnelSource]


def _flag(condition) -> object:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


@router.get("/funnel", response_model=FunnelOut)
def get_funnel(
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[AdminUser, Depends(get_current_admin)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> FunnelOut:
    """Businesses that signed up in the last ``days`` days and how far each got.

    Test accounts (METRICS_EXCLUDED_EMAILS), accounts flagged for review and team-member
    logins are left out. Each stage counts cohort members who have reached it, whatever order
    they did things in. One aggregate query per breakdown; no per-user work.
    """
    since = datetime.now(timezone.utc) - timedelta(days=days)
    revenue = and_(Invoice.issuer_id == User.id, Invoice.invoice_type == "revenue")
    has_invoice = exists().where(revenue)
    has_paid = exists().where(
        revenue,
        Invoice.status == "paid",
        or_(Invoice.payment_review_status.is_(None), Invoice.payment_review_status != "rejected"),
    )
    is_team_member = exists().where(TeamMember.user_id == User.id)
    conditions = {
        "verified": User.phone_verified.is_(True),
        "niche_chosen": User.business_niche_confirmed_at.isnot(None),
        "store_live": and_(
            User.storefront_enabled.is_(True),
            User.storefront_slug.isnot(None),
            User.storefront_slug != "",
            User.store_status == "active",
        ),
        "first_invoice": has_invoice,
        "first_paid": has_paid,
    }
    filters = [User.created_at >= since, ~is_team_member]
    excluded = _money_excluded_user_ids(db)
    if excluded:
        filters.append(User.id.notin_(excluded))

    totals = db.query(func.count(User.id), *(_flag(cond) for cond in conditions.values())).filter(*filters).one()
    counts = dict(zip(("signed_up", *conditions), (int(value or 0) for value in totals), strict=True))

    source = func.coalesce(
        func.nullif(func.trim(User.utm_source), ""), func.nullif(func.trim(User.signup_source), ""), "organic"
    ).label("source")
    rows = (
        db.query(source, func.count(User.id), _flag(has_invoice), _flag(has_paid))
        .filter(*filters)
        .group_by(source)
        .order_by(func.count(User.id).desc(), source)
        .all()
    )
    return FunnelOut(
        window_days=days,
        stages=[FunnelStage(key=key, label=label, count=counts[key]) for key, label in STAGES],
        by_source=[
            FunnelSource(source=str(src), signed_up=int(n), first_invoice=int(inv or 0), first_paid=int(paid or 0))
            for src, n, inv, paid in rows
        ],
    )

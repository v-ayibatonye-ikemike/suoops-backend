"""Admin review of financial integrity alerts."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.rate_limit import limiter
from app.api.routes_admin import _require_super_admin
from app.api.routes_admin_auth import get_current_admin
from app.core.audit import log_audit_event
from app.db.session import get_db
from app.models.integrity_models import IntegrityAlert, WalletEntry
from app.models.models import User, utcnow
from app.services import financial_integrity

router = APIRouter(prefix="/admin/integrity", tags=["admin"])


class ResolveIn(BaseModel):
    note: str = Field(min_length=10, max_length=500)


def _alert_out(alert: IntegrityAlert, names: dict[int, str]) -> dict:
    return {
        "id": alert.id,
        "check": alert.check,
        "label": financial_integrity.CHECKS.get(alert.check, alert.check),
        "subject": alert.subject,
        "user_id": alert.user_id,
        "business_name": names.get(alert.user_id) if alert.user_id else None,
        "amount_kobo": alert.amount_kobo,
        "details": alert.details or {},
        "first_seen_at": alert.first_seen_at.isoformat(),
        "last_seen_at": alert.last_seen_at.isoformat(),
        "resolved_at": alert.resolved_at.isoformat() if alert.resolved_at else None,
        "resolution_note": alert.resolution_note,
    }


@router.get("/alerts")
def list_alerts(
    status: Literal["open", "resolved"] = "open",
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    db: Session = Depends(get_db),
    admin_user=Depends(get_current_admin),
) -> dict:
    query = db.query(IntegrityAlert).filter(
        IntegrityAlert.resolved_at.is_(None) if status == "open" else IntegrityAlert.resolved_at.isnot(None)
    )
    ordered = query.order_by(IntegrityAlert.last_seen_at.desc(), IntegrityAlert.id.desc())
    alerts = ordered.offset(offset).limit(limit).all()
    user_ids = {alert.user_id for alert in alerts if alert.user_id}
    names = {
        uid: business or name
        for uid, business, name in db.query(User.id, User.business_name, User.name).filter(User.id.in_(user_ids))
    } if user_ids else {}
    log_audit_event("admin.integrity.view", user_id=admin_user.id, status_filter=status)
    return {
        "total": query.count(),
        "open_by_check": dict(
            db.query(IntegrityAlert.check, func.count(IntegrityAlert.id)).filter(IntegrityAlert.resolved_at.is_(None))
            .group_by(IntegrityAlert.check).all()
        ),
        "items": [_alert_out(alert, names) for alert in alerts],
    }


@router.post("/run")
@limiter.limit("3/minute")
def run_reconciliation(request: Request, db: Session = Depends(get_db), admin_user=Depends(get_current_admin)) -> dict:
    _require_super_admin(admin_user)
    opened = financial_integrity.reconcile(db)
    log_audit_event("admin.integrity.run", user_id=admin_user.id, opened=len(opened))
    return {"opened": len(opened)}


@router.post("/alerts/{alert_id}/resolve")
@limiter.limit("20/minute")
def resolve_alert(
    request: Request, alert_id: int, body: ResolveIn,
    db: Session = Depends(get_db), admin_user=Depends(get_current_admin),
) -> dict:
    """Close an alert. Resolving wallet drift accepts the current balance with an audited ledger adjustment."""
    _require_super_admin(admin_user)
    alert = db.query(IntegrityAlert).filter_by(id=alert_id).with_for_update().one_or_none()
    if alert is None:
        raise HTTPException(404, "Alert not found.")
    if alert.resolved_at is not None:
        raise HTTPException(409, "This alert is already resolved.")
    adjustment = None
    if alert.check == "wallet_drift" and alert.user_id:
        user = db.query(User).filter_by(id=alert.user_id).with_for_update().one()
        recorded = sum(amount for (amount,) in db.query(WalletEntry.amount_kobo).filter_by(user_id=user.id))
        adjustment = int(user.wallet_balance_kobo or 0) - int(recorded)
        if adjustment:
            db.add(WalletEntry(
                user_id=user.id, amount_kobo=adjustment, kind="reconciliation_adjustment",
                note=body.note[:255], admin_id=admin_user.id,
            ))
    alert.resolved_at = utcnow()
    alert.resolved_by = admin_user.id
    alert.resolution_note = body.note
    db.commit()
    log_audit_event(
        "admin.integrity.resolve", user_id=admin_user.id, alert_id=alert.id, check=alert.check,
        target_user_id=alert.user_id, adjustment_kobo=adjustment,
    )
    return {"resolved": True, "adjustment_kobo": adjustment}

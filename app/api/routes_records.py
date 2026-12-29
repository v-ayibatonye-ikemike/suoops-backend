"""Full records export ("Your records are yours")."""

from __future__ import annotations

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from app.api.dependencies import require_admin_role
from app.api.rate_limit import limiter
from app.core.audit import log_audit_event
from app.db.session import get_db
from app.models.models import User
from app.services.records_export import build_records_zip

router = APIRouter(prefix="/records", tags=["records"])


@router.get("/export")
@limiter.limit("3/hour")
def export_all_records(
    request: Request,
    owner_id: Annotated[int, Depends(require_admin_role)],
    db: Annotated[Session, Depends(get_db)],
):
    """ZIP of CSVs with all of the account's records. Account owners/team admins only."""
    user = db.get(User, owner_id)
    payload = build_records_zip(db, owner_id, user.business_name if user else None)
    log_audit_event("records.exported", user_id=owner_id, data_owner_id=owner_id, size_bytes=len(payload))
    filename = f"suoops-records-{dt.date.today().isoformat()}.zip"
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )

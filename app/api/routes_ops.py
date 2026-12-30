"""Production board, cash on delivery, rider settlement and merchant statements (``/ops``)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id, require_admin_role
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.db.session import get_db
from app.models.ops_models import OpsSettings
from app.services import cod, ops_board
from app.services.ops_board import BoardError

router = APIRouter(prefix="/ops", tags=["ops"])

Db = Annotated[Session, Depends(get_db)]
Owner = Annotated[int, Depends(get_data_owner_id)]
CurrentUser = Annotated[int, Depends(get_current_user_id)]
Admin = [Depends(require_admin_role)]
Kind = Literal["order", "group"]
_ONE_LINE = r"^[^\r\n]+$"


def _fail(exc: BoardError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


# ── Board ─────────────────────────────────────────────────────────────────────


@router.get("/board")
def get_board(
    response: Response, owner_id: Owner, current_user_id: CurrentUser, db: Db,
    assignee: Annotated[str | None, Query(max_length=20, pattern=r"^(all|me|unassigned|\d+)$")] = None,
) -> dict:
    """Active jobs with due-date group, stage, at-risk flag, payment state and assignee."""
    _no_store(response)
    return ops_board.build_board(db, owner_id, current_user_id, assignee=assignee)


class StageIn(BaseModel):
    stage: Literal["todo", "in_progress", "ready", "done"]


@router.post("/board/items/{kind}/{ref_id}/stage")
def move_card(
    kind: Kind, ref_id: int, payload: StageIn, background_tasks: BackgroundTasks, owner_id: Owner, db: Db,
) -> dict:
    """Move a card. Team members can move cards, like they can update orders."""
    try:
        return ops_board.move(db, owner_id, kind, ref_id, payload.stage, background_tasks)
    except BoardError as exc:
        raise _fail(exc) from exc


class AssigneeIn(BaseModel):
    user_id: int | None = Field(default=None, gt=0)


@router.put("/board/items/{kind}/{ref_id}/assignee", dependencies=Admin)
def assign_card(kind: Kind, ref_id: int, payload: AssigneeIn, owner_id: Owner, db: Db) -> dict:
    try:
        return ops_board.assign(db, owner_id, kind, ref_id, payload.user_id)
    except BoardError as exc:
        raise _fail(exc) from exc


class GroupDueIn(BaseModel):
    due_at: dt.datetime | None = None


@router.put("/board/items/group/{ref_id}/due", dependencies=Admin)
def set_group_due(ref_id: int, payload: GroupDueIn, owner_id: Owner, db: Db) -> dict:
    try:
        return ops_board.set_group_due(db, owner_id, ref_id, payload.due_at)
    except BoardError as exc:
        raise _fail(exc) from exc


@router.get("/board/team")
def board_team(owner_id: Owner, db: Db) -> dict:
    return {"people": ops_board.team_people(db, owner_id)}


class OpsSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    at_risk_days: int | None = Field(default=None, ge=0, le=ops_board.MAX_AT_RISK_DAYS)
    digest_enabled: bool | None = None
    delivery_code_default: bool | None = None


@router.get("/settings")
def get_ops_settings(owner_id: Owner, db: Db) -> dict:
    return ops_board.settings_out(ops_board.get_settings(db, owner_id))


@router.put("/settings", dependencies=Admin)
def put_ops_settings(payload: OpsSettingsIn, owner_id: Owner, db: Db) -> dict:
    row: OpsSettings = ops_board.ensure_settings(db, owner_id)
    for key, value in payload.model_dump(exclude_none=True).items():
        setattr(row, key, value)
    db.commit()
    return ops_board.settings_out(row)


# ── Cash on delivery ──────────────────────────────────────────────────────────


@router.get("/deliveries")
def list_deliveries(response: Response, owner_id: Owner, db: Db) -> dict:
    _no_store(response)
    return {"deliveries": cod.open_deliveries(db, owner_id)}


class CodIn(BaseModel):
    cod: bool = True
    amount: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    require_code: bool = False


@router.put("/deliveries/{request_id}/cod", dependencies=Admin)
@limiter.limit("30/hour")
def put_cod(
    request: Request, request_id: int, payload: CodIn, background_tasks: BackgroundTasks, owner_id: Owner, db: Db,
) -> dict:
    """Cash on delivery (amount defaults to what's still owed) and/or a delivery code for the receiver."""
    if not payload.cod and not payload.require_code:
        raise HTTPException(422, "Choose cash on delivery, a delivery code, or both.")
    try:
        return cod.set_cod(db, owner_id, request_id, amount=payload.amount, cod=payload.cod,
                           require_code=payload.require_code, background_tasks=background_tasks)
    except BoardError as exc:
        raise _fail(exc) from exc


@router.delete("/deliveries/{request_id}/cod", status_code=204, dependencies=Admin)
def delete_cod(request_id: int, owner_id: Owner, db: Db) -> None:
    try:
        cod.clear_cod(db, owner_id, request_id)
    except BoardError as exc:
        raise _fail(exc) from exc


@router.post("/deliveries/{request_id}/code", dependencies=Admin)
@limiter.limit("10/hour")
def resend_code(request: Request, request_id: int, owner_id: Owner, db: Db) -> dict:
    """Send the receiver a new code (the old one stops working and the lock resets)."""
    try:
        return cod.resend_code(db, owner_id, request_id)
    except BoardError as exc:
        raise _fail(exc) from exc


# ── Settlement ────────────────────────────────────────────────────────────────


@router.get("/settlement")
def get_settlement(
    response: Response, owner_id: Owner, db: Db, date: dt.date | None = None,
) -> dict:
    _no_store(response)
    return cod.settlement(db, owner_id, date or ops_board.lagos_today())


class HandoverIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rider_key: str = Field(min_length=1, max_length=110, pattern=_ONE_LINE)
    rider_name: str | None = Field(default=None, max_length=100, pattern=_ONE_LINE)
    date: dt.date
    amount: Decimal = Field(gt=0, le=100_000_000, decimal_places=2)
    method: Literal["cash", "transfer"] = "cash"
    note: str | None = Field(default=None, max_length=200)


@router.post("/settlement/handover", status_code=201, dependencies=Admin)
def post_handover(payload: HandoverIn, owner_id: Owner, current_user_id: CurrentUser, db: Db) -> dict:
    if payload.date > ops_board.lagos_today():
        raise HTTPException(422, "Choose today or an earlier day.")
    try:
        handover = cod.record_handover(
            db, owner_id, current_user_id, rider_key_value=payload.rider_key, rider_name=payload.rider_name,
            day=payload.date, amount=payload.amount, method=payload.method, note=payload.note,
        )
    except BoardError as exc:
        raise _fail(exc) from exc
    return {"id": handover.id, **cod.settlement(db, owner_id, payload.date)}


@router.delete("/settlement/handover/{handover_id}", status_code=204, dependencies=Admin)
def delete_handover(handover_id: int, owner_id: Owner, db: Db) -> None:
    try:
        cod.delete_handover(db, owner_id, handover_id)
    except BoardError as exc:
        raise _fail(exc) from exc


# ── Merchants (dispatch) ──────────────────────────────────────────────────────


class MerchantIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=120, pattern=_ONE_LINE)
    phone: str | None = Field(default=None, max_length=24)
    email: EmailStr | None = None
    pickup_address: str | None = Field(default=None, max_length=200, pattern=_ONE_LINE)
    default_fee: Decimal | None = Field(default=None, ge=0, le=10_000_000, decimal_places=2)
    auto_invoice: bool = False

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str | None) -> str | None:
        if not value:
            return None
        phone = cod._phone(value)
        if phone is None:
            raise ValueError("Enter a valid phone number.")
        return phone


class MerchantPatch(MerchantIn):
    name: str | None = Field(default=None, min_length=1, max_length=120, pattern=_ONE_LINE)
    auto_invoice: bool | None = None


@router.get("/merchants")
def get_merchants(owner_id: Owner, db: Db) -> dict:
    # Merchant fee invoices are normal SuoOps invoices: each one pays at least this fee.
    return {"merchants": cod.list_merchants(db, owner_id), "invoice_fee_from": str(cod.invoice_fee(db, owner_id, 0))}


@router.post("/merchants", status_code=201, dependencies=Admin)
def post_merchant(payload: MerchantIn, owner_id: Owner, db: Db) -> dict:
    return cod.create_merchant(db, owner_id, **payload.model_dump())


@router.patch("/merchants/{merchant_id}", dependencies=Admin)
def patch_merchant(merchant_id: int, payload: MerchantPatch, owner_id: Owner, db: Db) -> dict:
    try:
        return cod.update_merchant(db, owner_id, merchant_id, **payload.model_dump(exclude_unset=True))
    except BoardError as exc:
        raise _fail(exc) from exc


@router.get("/merchants/{merchant_id}/statement")
def merchant_statement(
    merchant_id: int, owner_id: Owner, db: Db, response: Response,
    start: dt.date | None = None, end: dt.date | None = None,
    format: Literal["json", "csv"] = "json",  # noqa: A002 - query parameter name
):
    today = ops_board.lagos_today()
    end = end or today
    start = start or end.replace(day=1)
    if start > end or (end - start).days > 366:
        raise HTTPException(422, "Choose a date range of up to a year.")
    try:
        data = cod.statement(db, owner_id, merchant_id, start, end)
    except BoardError as exc:
        raise _fail(exc) from exc
    if format == "csv":
        filename = f"statement-{merchant_id}-{start.isoformat()}-{end.isoformat()}.csv"
        return Response(
            cod.statement_csv(data), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"',
                     "Cache-Control": "private, no-store"},
        )
    _no_store(response)
    return data


class MerchantInvoiceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Lagos dates (inclusive). Leave both empty to bill every delivered job not invoiced yet.
    start: dt.date | None = None
    end: dt.date | None = None


@router.post("/merchants/{merchant_id}/invoice", dependencies=Admin)
@limiter.limit("20/hour")
def invoice_merchant(
    request: Request, merchant_id: int, payload: MerchantInvoiceIn, background_tasks: BackgroundTasks,
    owner_id: Owner, current_user_id: CurrentUser, db: Db,
) -> dict:
    """One SuoOps invoice, sent to the merchant, for delivered jobs' fees not invoiced yet (each at most once)."""
    if payload.start and payload.end and payload.start > payload.end:
        raise HTTPException(422, "The start date must be before the end date.")
    try:
        return cod.invoice_merchant(
            db, owner_id, merchant_id, payload.start, payload.end, actor_id=current_user_id,
            background_tasks=background_tasks,
        )
    except BoardError as exc:
        raise _fail(exc) from exc


class BulkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=100_000)
    dry_run: bool = True
    needed_by: dt.datetime | None = None


@router.post("/merchants/{merchant_id}/deliveries/bulk", dependencies=Admin)
@limiter.limit("30/hour")
def bulk_deliveries(
    request: Request, merchant_id: int, payload: BulkIn, background_tasks: BackgroundTasks, owner_id: Owner, db: Db,
) -> dict:
    """Check (``dry_run``) or create many deliveries for a merchant from pasted rows. All or nothing."""
    try:
        merchant, _ = cod.owned_merchant(db, owner_id, merchant_id)
    except BoardError as exc:
        raise _fail(exc) from exc
    rows, errors = cod.parse_bulk(payload.text, merchant.default_fee)
    if payload.dry_run or errors or not rows:
        return {"rows": rows, "errors": errors, "created": [], "receiver_invoices": 0, "receiver_invoice_errors": []}
    needed_by = payload.needed_by.astimezone(dt.UTC) if payload.needed_by else None
    ids = cod.create_merchant_deliveries(db, owner_id, merchant_id, rows, needed_by=needed_by)
    # Cash on delivery needs the receiver's invoice (sent to them); jobs whose invoice fails stay blocked.
    sent = cod.issue_receiver_invoices(db, owner_id, ids, background_tasks)
    return {"rows": rows, "errors": [], "created": ids, **sent}

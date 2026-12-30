"""Job cards (intake log), quotes (estimates) and their private customer links."""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.api.dependencies import get_data_owner_id
from app.api.rate_limit import limiter
from app.api.routes_auth import get_current_user_id
from app.db.session import get_db
from app.models import models
from app.models.job_models import JobCard, JobCardEvent, JobCardIdentifier, JobCardPhoto, Quote
from app.models.schemas import InvoiceCreate, InvoiceLineIn
from app.models.team_models import Team, TeamMember
from app.services import job_cards as jobs

router = APIRouter(prefix="/jobs", tags=["jobs"])
quotes_router = APIRouter(prefix="/quotes", tags=["quotes"])
public_router = APIRouter(prefix="/public", tags=["jobs"])

OwnerId = Annotated[int, Depends(get_data_owner_id)]
UserId = Annotated[int, Depends(get_current_user_id)]
Db = Annotated[Session, Depends(get_db)]
_ONE_LINE = r"^[^\r\n]*$"
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
MAX_PAGE = 100


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


def _raise(exc: jobs.JobError) -> None:
    raise HTTPException(exc.status, str(exc)) from exc


def _phone(value: str | None) -> str | None:
    return jobs.normalise_phone(value)


class Identifier(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=40, pattern=_ONE_LINE)
    value: str = Field(min_length=1, max_length=80, pattern=_ONE_LINE)


class CustomerFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    customer_name: str = Field(min_length=1, max_length=100, pattern=_ONE_LINE)
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = Field(default=None, max_length=255)

    @field_validator("customer_phone")
    @classmethod
    def _valid_phone(cls, value: str | None) -> str | None:
        return _phone(value)


class JobIn(CustomerFields):
    item_type: str = Field(default="other", min_length=1, max_length=30, pattern=r"^[a-z_ ]+$")
    item_description: str = Field(min_length=1, max_length=200, pattern=_ONE_LINE)
    item_count: int | None = Field(default=None, ge=1, le=999)
    identifiers: list[Identifier] = Field(default_factory=list, max_length=10)
    complaint: str | None = Field(default=None, max_length=2000)
    condition_notes: str | None = Field(default=None, max_length=2000)
    promised_date: dt.date | None = None
    assigned_user_id: int | None = Field(default=None, gt=0)


class JobPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    customer_name: str | None = Field(default=None, min_length=1, max_length=100, pattern=_ONE_LINE)
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = Field(default=None, max_length=255)
    item_type: str | None = Field(default=None, min_length=1, max_length=30, pattern=r"^[a-z_ ]+$")
    item_description: str | None = Field(default=None, min_length=1, max_length=200, pattern=_ONE_LINE)
    item_count: int | None = Field(default=None, ge=1, le=999)
    identifiers: list[Identifier] | None = Field(default=None, max_length=10)
    complaint: str | None = Field(default=None, max_length=2000)
    condition_notes: str | None = Field(default=None, max_length=2000)
    promised_date: dt.date | None = None
    assigned_user_id: int | None = Field(default=None, gt=0)

    @field_validator("customer_phone")
    @classmethod
    def _valid_phone(cls, value: str | None) -> str | None:
        return _phone(value)


class StatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Literal["received", "diagnosing", "awaiting_approval", "in_progress", "ready", "collected", "cancelled"]
    note: str | None = Field(default=None, max_length=300)
    notify: bool = True


class NoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    note: str = Field(min_length=1, max_length=300)


class PhotoIn(BaseModel):
    photo: str = Field(min_length=4, max_length=600_000)


def _staff(db: Session, owner_id: int) -> dict[int, str]:
    """The owner and their team members, by user id."""
    owner = db.get(models.User, owner_id)
    staff = {owner_id: (owner.name or owner.business_name or "Owner") if owner else "Owner"}
    rows = (
        db.query(models.User.id, models.User.name)
        .join(TeamMember, TeamMember.user_id == models.User.id)
        .join(Team, Team.id == TeamMember.team_id)
        .filter(Team.admin_user_id == owner_id)
        .all()
    )
    staff.update({user_id: name or "Team member" for user_id, name in rows})
    return staff


def _check_staff(db: Session, owner_id: int, user_id: int | None) -> None:
    if user_id is not None and user_id not in _staff(db, owner_id):
        raise HTTPException(422, "Choose someone on your team.")


def _job(db: Session, owner_id: int, job_id: int, *, lock: bool = False) -> JobCard:
    query = db.query(JobCard).filter(JobCard.id == job_id, JobCard.user_id == owner_id)
    if lock:
        query = query.populate_existing().with_for_update()
    job = query.one_or_none()
    if job is None:
        raise HTTPException(404, "Job card not found.")
    return job


def _photo_ids(db: Session, job: JobCard) -> list[int]:
    return [pid for (pid,) in db.query(JobCardPhoto.id).filter_by(job_id=job.id).order_by(JobCardPhoto.id)]


def _detail(db: Session, job: JobCard) -> dict:
    return jobs.job_detail(db, job, _photo_ids(db, job), _staff(db, job.user_id))


# ── Owner: job cards ──────────────────────────────────────────────────────────


@router.get("")
def list_jobs(
    owner_id: OwnerId, db: Db, response: Response,
    status: str = Query("open", max_length=20), q: str | None = Query(None, max_length=80),
    assigned_to: int | None = Query(None, gt=0),
    limit: int = Query(50, ge=1, le=MAX_PAGE), offset: int = Query(0, ge=0),
) -> dict:
    """Jobs newest first. ``status`` is a stage, ``open`` (not collected or cancelled) or ``all``."""
    _no_store(response)
    query = db.query(JobCard).filter(JobCard.user_id == owner_id)
    if status == "open":
        query = query.filter(JobCard.status.in_(jobs.OPEN_STATUSES))
    elif status in jobs.STATUSES:
        query = query.filter(JobCard.status == status)
    elif status != "all":
        raise HTTPException(422, "Unknown job stage.")
    if assigned_to is not None:
        query = query.filter(JobCard.assigned_user_id == assigned_to)
    if q and q.strip():
        query = query.filter(_search(owner_id, q.strip()))
    total = query.count()
    rows = query.order_by(JobCard.id.desc()).offset(offset).limit(limit).all()
    counts = dict(
        db.query(JobCard.status, func.count(JobCard.id)).filter(JobCard.user_id == owner_id)
        .group_by(JobCard.status).all()
    )
    return {
        "items": [jobs.job_summary(job) for job in rows], "total": total,
        "counts": {s: int(counts.get(s, 0)) for s in jobs.STATUSES},
    }


def _search(owner_id: int, q: str):
    like = f"%{q.lower()}%"
    key = jobs.identifier_key(q)
    tag = re.fullmatch(r"(?i)(?:jc-?)?(\d{1,18})", q.strip()) if len(q) <= 32 else None
    if tag and int(tag.group(1)) >= 10**9:
        tag = None
    conditions = [
        func.lower(JobCard.customer_name).like(like),
        func.lower(JobCard.item_description).like(like),
        JobCard.customer_phone.like(f"%{re.sub(r'\D', '', q)}%") if re.sub(r"\D", "", q) else None,
        JobCard.tag_number == int(tag.group(1)) if tag else None,
        JobCard.id.in_(
            JobCardIdentifier.__table__.select()
            .with_only_columns(JobCardIdentifier.job_id)
            .where(JobCardIdentifier.user_id == owner_id, JobCardIdentifier.value_key.like(f"%{key}%"))
        ) if key else None,
    ]
    return or_(*[c for c in conditions if c is not None])


@router.get("/history")
def job_history(
    owner_id: OwnerId, db: Db, response: Response,
    identifier: str | None = Query(None, max_length=80), phone: str | None = Query(None, max_length=24),
) -> dict:
    """Every job for one identifier (e.g. plate ABC123) or one customer phone, newest first."""
    _no_store(response)
    query = db.query(JobCard).filter(JobCard.user_id == owner_id)
    if identifier and jobs.identifier_key(identifier):
        ids = db.query(JobCardIdentifier.job_id).filter(
            JobCardIdentifier.user_id == owner_id, JobCardIdentifier.value_key == jobs.identifier_key(identifier),
        )
        query = query.filter(JobCard.id.in_(ids))
    elif phone:
        try:
            key = jobs.normalise_phone(phone)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        query = query.filter(JobCard.contact_key == key)
    else:
        raise HTTPException(422, "Enter an identifier (like a plate number) or a phone number.")
    rows = query.order_by(JobCard.id.desc()).limit(MAX_PAGE).all()
    return {"items": [jobs.job_summary(job) for job in rows]}


@router.get("/staff")
def list_staff(owner_id: OwnerId, db: Db, response: Response) -> dict:
    _no_store(response)
    return {"staff": [{"user_id": uid, "name": name} for uid, name in _staff(db, owner_id).items()]}


@router.get("/customers")
def find_customers(
    owner_id: OwnerId, db: Db, response: Response, q: str = Query(..., min_length=2, max_length=60),
) -> dict:
    """This business's past customers (from invoices and job cards) matching a name or phone."""
    _no_store(response)
    like = f"%{q.strip().lower()}%"
    digits = re.sub(r"\D", "", q)
    found: dict[str, dict] = {}
    customer = models.Customer
    match = [func.lower(customer.name).like(like)] + ([customer.phone.like(f"%{digits}%")] if digits else [])
    rows = (
        db.query(customer.name, customer.phone, customer.email)
        .join(models.Invoice, models.Invoice.customer_id == customer.id)
        .filter(models.Invoice.issuer_id == owner_id, models.Invoice.invoice_type == "revenue", or_(*match))
        .distinct().limit(10).all()
    )
    job_match = [func.lower(JobCard.customer_name).like(like)] + (
        [JobCard.customer_phone.like(f"%{digits}%")] if digits else []
    )
    job_rows = (
        db.query(JobCard.customer_name, JobCard.customer_phone, JobCard.customer_email)
        .filter(JobCard.user_id == owner_id, or_(*job_match))
        .order_by(JobCard.id.desc()).limit(10).all()
    )
    for name, phone, email in [*job_rows, *rows]:
        key = (phone or email or name or "").lower()
        if key and key not in found:
            found[key] = {"name": name, "phone": phone, "email": email}
    return {"customers": list(found.values())[:10]}


@router.post("", status_code=201)
@limiter.limit("60/minute")
def create_job(request: Request, payload: JobIn, owner_id: OwnerId, user_id: UserId, db: Db) -> dict:
    _check_staff(db, owner_id, payload.assigned_user_id)
    tag = jobs.next_tag_number(db, owner_id)
    job = JobCard(
        user_id=owner_id, tag_number=tag, customer_name=payload.customer_name,
        customer_phone=payload.customer_phone, customer_email=payload.customer_email,
        contact_key=jobs.contact_key(payload.customer_phone, payload.customer_email),
        item_type=payload.item_type.strip().replace(" ", "_"), item_description=payload.item_description,
        item_count=payload.item_count, complaint=payload.complaint or None,
        condition_notes=payload.condition_notes or None, promised_date=payload.promised_date,
        assigned_user_id=payload.assigned_user_id, status="received", public_token=jobs.new_token(),
        created_by_user_id=user_id,
    )
    db.add(job)
    db.flush()
    jobs.set_identifiers(db, job, [i.model_dump() for i in payload.identifiers])
    db.add(JobCardEvent(job_id=job.id, from_status=None, status="received", actor_user_id=user_id))
    db.commit()
    db.refresh(job)
    return _detail(db, job)


@router.get("/{job_id}")
def get_job(job_id: int, owner_id: OwnerId, db: Db, response: Response) -> dict:
    _no_store(response)
    return _detail(db, _job(db, owner_id, job_id))


@router.patch("/{job_id}")
def update_job(job_id: int, payload: JobPatch, owner_id: OwnerId, db: Db) -> dict:
    job = _job(db, owner_id, job_id, lock=True)
    changes = payload.model_dump(exclude_unset=True)
    if "customer_name" in changes and not changes["customer_name"]:
        raise HTTPException(422, "Enter the customer's name.")
    if "item_description" in changes and not changes["item_description"]:
        raise HTTPException(422, "Describe the item.")
    if "assigned_user_id" in changes:
        _check_staff(db, owner_id, changes["assigned_user_id"])
    identifiers = changes.pop("identifiers", None)
    for field, value in changes.items():
        if field == "item_type" and value:
            value = value.strip().replace(" ", "_")
        if field in ("complaint", "condition_notes") and value == "":
            value = None
        setattr(job, field, value)
    if "customer_phone" in changes or "customer_email" in changes:
        job.contact_key = jobs.contact_key(job.customer_phone, job.customer_email)
    if identifiers is not None:
        jobs.set_identifiers(db, job, identifiers)
    db.commit()
    db.refresh(job)
    return _detail(db, job)


@router.post("/{job_id}/status")
def set_status(
    job_id: int, payload: StatusIn, background_tasks: BackgroundTasks, owner_id: OwnerId, user_id: UserId, db: Db,
) -> dict:
    job = _job(db, owner_id, job_id, lock=True)
    warning = None
    note = payload.note or None
    invoiced = None
    if payload.status in jobs.HANDOVER_STATUSES and payload.status != job.status:
        invoiced = jobs.job_invoice_quote(db, job)
        if invoiced is None:
            raise HTTPException(409, jobs.INVOICE_REQUIRED)
    if payload.status == "collected" and invoiced is not None:
        # Never blocks the handover: the owner may trust the customer to pay later.
        warning = jobs.unpaid_warning(jobs.invoice_state(invoiced))
        if warning:
            note = "; ".join(filter(None, [note, "Handed over before the invoice was fully paid"]))[:300]
    try:
        changed = jobs.change_status(db, job, payload.status, user_id, note)
    except jobs.JobError as exc:
        db.rollback()
        _raise(exc)
    if changed and payload.status == "in_progress":
        # Back to work after Ready: tell the customer again when it is ready the second time.
        job.ready_notified_at = None
    db.commit()
    if changed and payload.status == "ready" and payload.notify and (job.customer_phone or job.customer_email):
        background_tasks.add_task(jobs.notify_ready, job.id)
    db.refresh(job)
    return {**_detail(db, job), "warning": warning if changed else None}


@router.post("/{job_id}/notes")
def add_job_note(job_id: int, payload: NoteIn, owner_id: OwnerId, user_id: UserId, db: Db) -> dict:
    job = _job(db, owner_id, job_id, lock=True)
    jobs.add_note(db, job, payload.note, user_id)
    db.commit()
    db.refresh(job)
    return _detail(db, job)


@router.post("/{job_id}/photos", status_code=201)
@limiter.limit("30/minute")
def add_photo(request: Request, job_id: int, payload: PhotoIn, owner_id: OwnerId, db: Db) -> dict:
    """Store an intake photo: re-encoded to a small WebP with its metadata (location, device) removed."""
    from app.api.routes_storefront import _reference_photo

    job = _job(db, owner_id, job_id, lock=True)
    if db.query(func.count(JobCardPhoto.id)).filter_by(job_id=job.id).scalar() >= jobs.MAX_PHOTOS:
        raise HTTPException(409, f"A job card can have up to {jobs.MAX_PHOTOS} photos.")
    photo = JobCardPhoto(job_id=job.id, user_id=owner_id, data=_reference_photo(payload.photo))
    db.add(photo)
    db.commit()
    return {"id": photo.id, "photo_ids": _photo_ids(db, job)}


@router.get("/{job_id}/photos/{photo_id}")
def get_photo(job_id: int, photo_id: int, owner_id: OwnerId, db: Db, response: Response) -> dict:
    _no_store(response)
    data = db.query(JobCardPhoto.data).filter_by(id=photo_id, job_id=job_id, user_id=owner_id).scalar()
    if data is None:
        raise HTTPException(404, "Photo not found.")
    return {"id": photo_id, "photo": data, "content_type": "image/webp"}


@router.delete("/{job_id}/photos/{photo_id}")
def delete_photo(job_id: int, photo_id: int, owner_id: OwnerId, db: Db) -> dict:
    deleted = db.query(JobCardPhoto).filter_by(id=photo_id, job_id=job_id, user_id=owner_id).delete()
    if not deleted:
        raise HTTPException(404, "Photo not found.")
    db.commit()
    return {"deleted": True}


# ── Owner: quotes ─────────────────────────────────────────────────────────────


class QuoteLine(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    description: str = Field(min_length=1, max_length=160, pattern=_ONE_LINE)
    kind: Literal["parts", "labour", "other"] = "other"
    quantity: int = Field(default=1, ge=1, le=999)
    unit_price: Decimal = Field(default=Decimal("0"), ge=0, le=100_000_000, decimal_places=2)
    customer_supplied: bool = False


class QuoteFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str | None = Field(default=None, max_length=200, pattern=_ONE_LINE)
    lines: list[QuoteLine] = Field(min_length=1, max_length=50)
    notes: str | None = Field(default=None, max_length=2000)
    valid_until: dt.date | None = None


class QuoteIn(QuoteFields):
    job_id: int | None = Field(default=None, gt=0)
    customer_name: str | None = Field(default=None, min_length=1, max_length=100, pattern=_ONE_LINE)
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = Field(default=None, max_length=255)

    @field_validator("customer_phone")
    @classmethod
    def _valid_phone(cls, value: str | None) -> str | None:
        return _phone(value)

    @model_validator(mode="after")
    def _customer(self) -> QuoteIn:
        if self.job_id is None and not self.customer_name:
            raise ValueError("Enter the customer's name.")
        return self


class QuotePatch(QuoteFields):
    lines: list[QuoteLine] | None = Field(default=None, min_length=1, max_length=50)
    customer_name: str | None = Field(default=None, min_length=1, max_length=100, pattern=_ONE_LINE)
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = Field(default=None, max_length=255)

    @field_validator("customer_phone")
    @classmethod
    def _valid_phone(cls, value: str | None) -> str | None:
        return _phone(value)


class SendIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notify: bool = True


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["approved", "declined"]
    note: str | None = Field(default=None, max_length=300)


class ConvertIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    deposit_amount: Decimal | None = Field(default=None, gt=0, le=100_000_000, decimal_places=2)
    due_date: dt.datetime | None = None
    # Every invoice is sent to the buyer; fill in a contact here if the quote has none.
    customer_phone: str | None = Field(default=None, max_length=24)
    customer_email: EmailStr | None = Field(default=None, max_length=255)

    @field_validator("customer_phone")
    @classmethod
    def _valid_phone(cls, value: str | None) -> str | None:
        return _phone(value)


def _quote(db: Session, owner_id: int, quote_id: int, *, lock: bool = False) -> Quote:
    query = db.query(Quote).filter(Quote.id == quote_id, Quote.user_id == owner_id)
    if lock:
        query = query.populate_existing().with_for_update()
    quote = query.one_or_none()
    if quote is None:
        raise HTTPException(404, "Quote not found.")
    return quote


def _priced(lines: list[QuoteLine]) -> tuple[list[dict], Decimal]:
    # Free or small jobs are allowed: their invoice still pays the minimum SuoOps fee.
    return jobs.price_lines([line.model_dump() for line in lines])


@quotes_router.get("")
def list_quotes(
    owner_id: OwnerId, db: Db, response: Response,
    status: str = Query("all", max_length=12), job_id: int | None = Query(None, gt=0),
    limit: int = Query(50, ge=1, le=MAX_PAGE), offset: int = Query(0, ge=0),
) -> dict:
    """Quotes newest first. ``status`` is a stored status, ``expired`` or ``all``."""
    _no_store(response)
    query = db.query(Quote).filter(Quote.user_id == owner_id)
    if job_id is not None:
        query = query.filter(Quote.job_id == job_id)
    today = jobs.lagos_today()
    undecided = Quote.status.in_(("draft", "sent"))
    if status == "expired":
        query = query.filter(undecided, Quote.valid_until.isnot(None), Quote.valid_until < today)
    elif status in ("draft", "sent"):
        query = query.filter(
            Quote.status == status, or_(Quote.valid_until.is_(None), Quote.valid_until >= today),
        )
    elif status in jobs.QUOTE_STATUSES:
        query = query.filter(Quote.status == status)
    elif status != "all":
        raise HTTPException(422, "Unknown quote status.")
    total = query.count()
    rows = query.order_by(Quote.id.desc()).offset(offset).limit(limit).all()
    return {"items": [jobs.quote_summary(q) for q in rows], "total": total}


@quotes_router.post("", status_code=201)
@limiter.limit("60/minute")
def create_quote(request: Request, payload: QuoteIn, owner_id: OwnerId, user_id: UserId, db: Db) -> dict:
    job = _job(db, owner_id, payload.job_id) if payload.job_id is not None else None
    priced, total = _priced(payload.lines)
    number = jobs.next_quote_number(db, owner_id)
    quote = Quote(
        user_id=owner_id, quote_number=number, job_id=job.id if job else None,
        customer_name=payload.customer_name or job.customer_name,
        customer_phone=payload.customer_phone if payload.customer_name or payload.customer_phone or not job
        else job.customer_phone,
        customer_email=payload.customer_email if payload.customer_name or payload.customer_email or not job
        else job.customer_email,
        title=payload.title or (job.item_description if job else None), lines=priced, total=total,
        notes=payload.notes or None, valid_until=payload.valid_until, status="draft",
        public_token=jobs.new_token(), created_by_user_id=user_id,
    )
    db.add(quote)
    db.commit()
    db.refresh(quote)
    return jobs.quote_detail(quote)


@quotes_router.get("/invoice-fee")
def invoice_fee(
    owner_id: OwnerId, db: Db, response: Response, amount: Decimal = Query(..., ge=0, le=100_000_000),
) -> dict:
    """SuoOps fee the seller pays on an invoice for ``amount``; shown before every job or quote invoice."""
    _no_store(response)
    return jobs.fee_preview(db, owner_id, amount)


@quotes_router.get("/{quote_id}")
def get_quote(quote_id: int, owner_id: OwnerId, db: Db, response: Response) -> dict:
    _no_store(response)
    return jobs.quote_detail(_quote(db, owner_id, quote_id))


@quotes_router.patch("/{quote_id}")
def update_quote(quote_id: int, payload: QuotePatch, owner_id: OwnerId, db: Db) -> dict:
    """Edit a quote that hasn't been approved. A sent quote goes back to draft until it is sent again."""
    quote = _quote(db, owner_id, quote_id, lock=True)
    if quote.status not in ("draft", "sent", "declined"):
        raise HTTPException(409, "This quote was already approved or invoiced. Create a new quote instead.")
    changes = payload.model_dump(exclude_unset=True)
    if "customer_name" in changes and not changes["customer_name"]:
        raise HTTPException(422, "Enter the customer's name.")
    if payload.lines is not None:
        quote.lines, quote.total = _priced(payload.lines)
    changes.pop("lines", None)
    for field, value in changes.items():
        setattr(quote, field, value if value != "" else None)
    quote.status, quote.decided_at, quote.decided_by, quote.decision_note = "draft", None, None, None
    db.commit()
    db.refresh(quote)
    return jobs.quote_detail(quote)


@quotes_router.post("/{quote_id}/send")
def send_quote(
    quote_id: int, payload: SendIn, background_tasks: BackgroundTasks, owner_id: OwnerId, user_id: UserId, db: Db,
) -> dict:
    """Mark the quote sent (the customer can now approve it) and optionally message the link."""
    quote = _quote(db, owner_id, quote_id, lock=True)
    if quote.status not in ("draft", "sent"):
        raise HTTPException(409, "Only a draft quote can be sent. Edit it first to send it again.")
    if jobs.quote_expired(quote):
        raise HTTPException(409, "This quote has expired. Change the valid-until date, then send it.")
    quote.status = "sent"
    quote.sent_at = dt.datetime.now(dt.UTC)
    job = quote.job
    if job is not None and job.status in ("received", "diagnosing"):
        jobs.change_status(
            db, job, "awaiting_approval", user_id, f"Quote {jobs.quote_label(quote.quote_number)} sent", force=True,
        )
    db.commit()
    if payload.notify and (quote.customer_phone or quote.customer_email):
        background_tasks.add_task(jobs.notify_quote, quote.id)
    db.refresh(quote)
    owner = db.get(models.User, owner_id)
    share = (
        f"Hello {quote.customer_name}, here is quote {jobs.quote_label(quote.quote_number)} from "
        f"{jobs.store_name(owner)} for ₦{quote.total:,.2f}. Please approve or decline it here: "
        f"{jobs.quote_url(quote.public_token)}"
    )
    return {**jobs.quote_detail(quote), "share_text": share}


def _approve(db: Session, quote: Quote, by: str, note: str | None, actor_id: int | None) -> None:
    quote.status = "approved"
    quote.decided_at = dt.datetime.now(dt.UTC)
    quote.decided_by, quote.decision_note = by, note or None
    job = quote.job
    if job is not None and job.status in ("received", "diagnosing", "awaiting_approval"):
        who = "the customer" if by == "customer" else "the business"
        jobs.change_status(
            db, job, "in_progress", actor_id,
            f"Quote {jobs.quote_label(quote.quote_number)} approved by {who}", force=True,
        )


def _decline(db: Session, quote: Quote, by: str, note: str | None, actor_id: int | None) -> None:
    quote.status = "declined"
    quote.decided_at = dt.datetime.now(dt.UTC)
    quote.decided_by, quote.decision_note = by, note or None
    if quote.job is not None:
        who = "the customer" if by == "customer" else "the business"
        jobs.add_note(db, quote.job, f"Quote {jobs.quote_label(quote.quote_number)} declined by {who}", actor_id)


@quotes_router.post("/{quote_id}/decision")
def record_decision(quote_id: int, payload: DecisionIn, owner_id: OwnerId, user_id: UserId, db: Db) -> dict:
    """Record the customer's answer given outside the link (a call, in person)."""
    quote = _quote(db, owner_id, quote_id, lock=True)
    if quote.status not in ("draft", "sent"):
        raise HTTPException(409, "This quote already has an answer.")
    (_approve if payload.decision == "approved" else _decline)(db, quote, "business", payload.note, user_id)
    db.commit()
    db.refresh(quote)
    return jobs.quote_detail(quote)


@quotes_router.post("/{quote_id}/cancel")
def cancel_quote(quote_id: int, owner_id: OwnerId, db: Db) -> dict:
    quote = _quote(db, owner_id, quote_id, lock=True)
    if quote.status == "invoiced":
        raise HTTPException(409, "This quote already has an invoice. Cancel the invoice instead.")
    quote.status = "cancelled"
    db.commit()
    db.refresh(quote)
    return jobs.quote_detail(quote)


SEND_REQUIRED = (
    "Add the customer's WhatsApp number or email. Every invoice is sent to the buyer so they can pay on it, "
    "even when they pay cash."
)


class _InvoiceLine(InvoiceLineIn):
    """A job or quote line on its invoice. Customer-supplied parts and free work stay listed at ₦0."""

    unit_price: Decimal = Field(ge=0)


class _JobInvoiceCreate(InvoiceCreate):
    """Job/quote invoices may total ₦0 or less than the minimum sale; they still pay the minimum fee."""

    amount: Decimal = Field(..., ge=0)
    below_minimum_sale: bool = True


@quotes_router.post("/{quote_id}/invoice")
@limiter.limit("20/minute")
async def convert_to_invoice(
    request: Request, quote_id: int, payload: ConvertIn, background_tasks: BackgroundTasks,
    owner_id: OwnerId, user_id: UserId, db: Db,
) -> dict:
    """Turn an approved quote into an invoice, through the normal invoice flow.

    Every line carries over, labelled Parts or Labour; customer-supplied parts at ₦0.
    With ``deposit_amount`` the quote becomes a logged order whose first invoice asks for
    the deposit; the balance invoice is sent later from Orders.
    """
    return await _convert(request, quote_id, payload, background_tasks, owner_id, user_id, db)


async def _convert(
    request: Request, quote_id: int, payload: ConvertIn, background_tasks: BackgroundTasks,
    owner_id: int, user_id: int, db: Session,
) -> dict:
    from app.api.routes_invoice import create_invoice as create_invoice_route
    from app.models import schemas
    from app.services import storefront_orders as orders

    quote = _quote(db, owner_id, quote_id, lock=True)
    if quote.status == "invoiced":
        raise HTTPException(409, "This quote already has an invoice.")
    if quote.status != "approved":
        raise HTTPException(409, "Only an approved quote can become an invoice. Record the customer's approval first.")
    if payload.customer_phone or payload.customer_email:
        quote.customer_phone = payload.customer_phone or quote.customer_phone
        quote.customer_email = payload.customer_email or quote.customer_email
        job = quote.job
        if job is not None and not (job.customer_phone or job.customer_email):
            job.customer_phone, job.customer_email = quote.customer_phone, quote.customer_email
            job.contact_key = jobs.contact_key(job.customer_phone, job.customer_email)
    if not (quote.customer_phone or quote.customer_email):
        # No silent invoices: the buyer must receive it (bank details or pay link) to pay on it.
        raise HTTPException(422, SEND_REQUIRED)
    lines = jobs.invoice_lines(quote)
    data: dict = {
        "amount": quote.total, "lines": [_InvoiceLine(**line) for line in lines], "customer_name": quote.customer_name,
        "customer_phone": quote.customer_phone, "customer_email": quote.customer_email,
        "notes": jobs.invoice_notes(quote, quote.job), "due_date": payload.due_date,
    }
    if payload.deposit_amount is not None:
        row = models.StorefrontRequest(
            user_id=owner_id, source="seller", status="pending", customer_name=quote.customer_name,
            customer_phone=quote.customer_phone, customer_email=quote.customer_email, amount=quote.total,
            lines=[{**line, "unit_price": str(line["unit_price"])} for line in lines],
            notes=f"From quote {jobs.quote_label(quote.quote_number)}", tracking_token=orders.new_token(),
        )
        db.add(row)
        db.flush()
        data |= {"storefront_request_id": row.id, "deposit_amount": payload.deposit_amount}
        quote.storefront_request_id = row.id
    try:
        invoice_in = (schemas.InvoiceCreate if "deposit_amount" in data else _JobInvoiceCreate)(**data)
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    # Claimed in the same transaction the invoice commits in, so a double tap can't invoice twice.
    quote.status = "invoiced"
    db.flush()
    result = await create_invoice_route(
        data=invoice_in, request=request, background_tasks=background_tasks, current_user_id=user_id,
        data_owner_id=owner_id, db=db,
    )
    invoice = db.query(models.Invoice).filter_by(invoice_id=result.invoice_id, issuer_id=owner_id).one()
    quote = _quote(db, owner_id, quote_id, lock=True)
    quote.status, quote.invoice_id = "invoiced", invoice.id
    if quote.job is not None:
        label = jobs.quote_label(quote.quote_number)
        jobs.add_note(db, quote.job, f"Invoice {invoice.invoice_id} created from quote {label}", user_id)
    db.commit()
    db.refresh(quote)
    return {
        **jobs.quote_detail(quote), "invoice_id": invoice.invoice_id, "invoice_amount": str(invoice.amount),
        "invoice_fee": jobs.charged_fee(invoice) | {"note": jobs.FEE_NOTE},
        "delivery_status": getattr(result, "delivery_status", None),
    }


class JobInvoiceIn(ConvertIn):
    lines: list[QuoteLine] | None = Field(default=None, min_length=1, max_length=50)


@router.post("/{job_id}/invoice")
@limiter.limit("20/minute")
async def invoice_job(
    request: Request, job_id: int, payload: JobInvoiceIn, background_tasks: BackgroundTasks,
    owner_id: OwnerId, user_id: UserId, db: Db,
) -> dict:
    """Invoice a job before handover.

    Without ``lines`` the job's approved quote becomes the invoice. With ``lines`` (work done
    without a quote) they are saved as a quote approved by the business, then invoiced, so the
    job keeps a priced record of what was charged.
    """
    job = _job(db, owner_id, job_id, lock=True)
    if jobs.job_invoice_quote(db, job) is not None:
        raise HTTPException(409, "This job already has an invoice.")
    if job.status == "cancelled":
        raise HTTPException(409, "Reopen the job before invoicing it.")
    convert = ConvertIn.model_construct(**payload.model_dump(exclude={"lines"}))
    if payload.lines is None:
        quote = (
            db.query(Quote).filter_by(job_id=job.id, user_id=owner_id, status="approved")
            .order_by(Quote.id.desc()).first()
        )
        if quote is None:
            raise HTTPException(422, "Add what you are charging for, or get the quote approved first.")
    else:
        priced, total = _priced(payload.lines)
        quote = Quote(
            user_id=owner_id, quote_number=jobs.next_quote_number(db, owner_id), job_id=job.id,
            customer_name=job.customer_name, customer_phone=job.customer_phone, customer_email=job.customer_email,
            title=job.item_description, lines=priced, total=total, status="approved",
            decided_at=dt.datetime.now(dt.UTC), decided_by="business",
            decision_note="Invoiced straight from the job card", public_token=jobs.new_token(),
            created_by_user_id=user_id,
        )
        db.add(quote)
        db.flush()
    result = await _convert(request, quote.id, convert, background_tasks, owner_id, user_id, db)
    db.refresh(job)
    return {
        **_detail(db, job), "invoice_id": result["invoice_id"], "delivery_status": result["delivery_status"],
        "invoice_fee": result["invoice_fee"],
    }


# ── Public: customer links ────────────────────────────────────────────────────


def _by_token(db: Session, model, token: str, *, lock: bool = False):
    if not _TOKEN.fullmatch(token):
        return None
    query = db.query(model).filter(model.public_token == token)
    if lock:
        query = query.populate_existing().with_for_update()
    return query.one_or_none()


@public_router.get("/jobs/{token}")
@limiter.limit("60/minute")
def public_job(request: Request, token: str, response: Response, db: Db) -> dict:
    """The customer's status page: stage and promised date only."""
    job = _by_token(db, JobCard, token)
    if job is None:
        raise HTTPException(404, "Job not found.")
    _no_store(response)
    return jobs.job_public(db, job, db.get(models.User, job.user_id))


@public_router.get("/quotes/{token}")
@limiter.limit("60/minute")
def public_quote(request: Request, token: str, response: Response, db: Db) -> dict:
    quote = _by_token(db, Quote, token)
    if quote is None or quote.status in ("draft", "cancelled"):
        raise HTTPException(404, "Quote not found.")
    _no_store(response)
    return jobs.quote_public(quote, db.get(models.User, quote.user_id))


class PublicDecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    note: str | None = Field(default=None, max_length=300)


def _decide(db: Session, token: str, approve: bool, note: str | None, background_tasks: BackgroundTasks) -> dict:
    quote = _by_token(db, Quote, token, lock=True)
    if quote is None or quote.status in ("draft", "cancelled"):
        raise HTTPException(404, "Quote not found.")
    if quote.status != "sent":
        raise HTTPException(409, "This quote has already been answered.")
    if jobs.quote_expired(quote):
        raise HTTPException(409, "This quote has expired. Ask the business for a new one.")
    (_approve if approve else _decline)(db, quote, "customer", note, None)
    db.commit()
    background_tasks.add_task(jobs.notify_owner_decision, quote.id)
    db.refresh(quote)
    return jobs.quote_public(quote, db.get(models.User, quote.user_id))


@public_router.post("/quotes/{token}/approve")
@limiter.limit("10/minute")
def approve_quote(
    request: Request, token: str, payload: PublicDecisionIn, background_tasks: BackgroundTasks, db: Db,
) -> dict:
    return _decide(db, token, True, payload.note, background_tasks)


@public_router.post("/quotes/{token}/decline")
@limiter.limit("10/minute")
def decline_quote(
    request: Request, token: str, payload: PublicDecisionIn, background_tasks: BackgroundTasks, db: Db,
) -> dict:
    return _decide(db, token, False, payload.note, background_tasks)

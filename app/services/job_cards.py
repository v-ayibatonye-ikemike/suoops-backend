"""Job cards and quotes: numbering, stages, totals, public views and customer messages."""

from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.job_models import JobCard, JobCardEvent, JobCardIdentifier, Quote
from app.models.models import User

logger = logging.getLogger(__name__)

STATUSES = ("received", "diagnosing", "awaiting_approval", "in_progress", "ready", "collected", "cancelled")
OPEN_STATUSES = ("received", "diagnosing", "awaiting_approval", "in_progress", "ready")
LABELS = {
    "received": "Received",
    "diagnosing": "Checking the problem",
    "awaiting_approval": "Waiting for your approval",
    "in_progress": "Work in progress",
    "ready": "Ready for collection",
    "collected": "Collected",
    "cancelled": "Cancelled",
}
# Forward moves plus the usual corrections (back to work after a failed test, reopen a cancelled job).
TRANSITIONS = {
    "received": ("diagnosing", "awaiting_approval", "in_progress", "ready", "cancelled"),
    "diagnosing": ("received", "awaiting_approval", "in_progress", "ready", "cancelled"),
    "awaiting_approval": ("diagnosing", "in_progress", "cancelled"),
    "in_progress": ("awaiting_approval", "ready", "cancelled"),
    "ready": ("in_progress", "collected"),
    "collected": ("ready",),
    "cancelled": ("received",),
}
PUBLIC_STEPS = ("received", "diagnosing", "in_progress", "ready", "collected")
QUOTE_STATUSES = ("draft", "sent", "approved", "declined", "invoiced", "cancelled")
LINE_KINDS = ("parts", "labour", "other")
KIND_LABELS = {"parts": "Parts", "labour": "Labour", "other": "Other"}
MAX_PHOTOS = 6
# Every sale goes through a SuoOps invoice: a job can't be handed over until it has one.
HANDOVER_STATUSES = ("ready", "collected")
INVOICE_REQUIRED = (
    "Create the invoice before handing over. Turn the approved quote into an invoice, or use Invoice this job."
)


class JobError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def new_token() -> str:
    return secrets.token_urlsafe(24)


def _frontend() -> str:
    return settings.FRONTEND_URL.rstrip("/")


def job_url(token: str) -> str:
    return f"{_frontend()}/job/{token}"


def quote_url(token: str) -> str:
    return f"{_frontend()}/quote/{token}"


def tag_label(number: int) -> str:
    return f"JC-{number:04d}"


def quote_label(number: int) -> str:
    return f"Q-{number:04d}"


def normalise_phone(phone: str | None) -> str | None:
    """``+digits`` like invoices, or ``None``. Raises ``ValueError`` for an unusable number."""
    if phone is None or not phone.strip():
        return None
    from app.bot.whatsapp_client import WhatsAppClient

    digits = WhatsAppClient._clean_recipient(phone)
    if digits is None:
        raise ValueError("Enter a valid phone number, including its country code.")
    return f"+{digits}"


def contact_key(phone: str | None, email: str | None) -> str | None:
    return phone or ((email or "").strip().lower() or None)


def identifier_key(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())[:80]


def _aware(value: dt.datetime | None) -> dt.datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def _iso(value: dt.datetime | dt.date | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return _aware(value).isoformat()
    return value.isoformat()


def lagos_today() -> dt.date:
    from zoneinfo import ZoneInfo

    return dt.datetime.now(ZoneInfo("Africa/Lagos")).date()


def _lock_owner(db: Session, owner_id: int) -> None:
    """Serialise numbering per business (row lock on Postgres; SQLite writes are serial anyway)."""
    db.query(User.id).filter(User.id == owner_id).with_for_update().one()


def next_tag_number(db: Session, owner_id: int) -> int:
    _lock_owner(db, owner_id)
    current = db.query(func.max(JobCard.tag_number)).filter(JobCard.user_id == owner_id).scalar()
    return (current or 0) + 1


def next_quote_number(db: Session, owner_id: int) -> int:
    _lock_owner(db, owner_id)
    current = db.query(func.max(Quote.quote_number)).filter(Quote.user_id == owner_id).scalar()
    return (current or 0) + 1


def set_identifiers(db: Session, job: JobCard, identifiers: list[dict]) -> None:
    job.identifiers = identifiers
    db.query(JobCardIdentifier).filter(JobCardIdentifier.job_id == job.id).delete(synchronize_session=False)
    for item in identifiers:
        key = identifier_key(item["value"])
        if key:
            db.add(JobCardIdentifier(job_id=job.id, user_id=job.user_id, name=item["name"][:40], value_key=key))


def change_status(
    db: Session, job: JobCard, status: str, actor_id: int | None, note: str | None = None, *, force: bool = False,
) -> bool:
    """Move a job to ``status`` and log it. ``force`` skips the transition rules (automatic moves)."""
    if status not in STATUSES:
        raise JobError("Unknown job stage.", 422)
    if status == job.status:
        return False
    if not force and status not in TRANSITIONS[job.status]:
        raise JobError(f"A job that is {LABELS[job.status].lower()} can't move to {LABELS[status].lower()}.")
    if not force and status in HANDOVER_STATUSES and job_invoice_quote(db, job) is None:
        raise JobError(INVOICE_REQUIRED)
    db.add(JobCardEvent(job_id=job.id, from_status=job.status, status=status, note=note, actor_user_id=actor_id))
    job.status = status
    job.status_changed_at = dt.datetime.now(dt.UTC)
    return True


def job_invoice_quote(db: Session, job: JobCard) -> Quote | None:
    """The job's invoiced quote whose invoice is still live (not cancelled), newest first."""
    from app.models.models import Invoice

    return (
        db.query(Quote).join(Invoice, Invoice.id == Quote.invoice_id)
        .filter(
            Quote.job_id == job.id, Quote.user_id == job.user_id, Quote.status == "invoiced",
            Invoice.status != "cancelled",
        )
        .order_by(Quote.id.desc()).first()
    )


def invoice_state(quote: Quote) -> dict:
    """Invoice summary for a job. With a deposit, it is paid only once the balance invoice is paid."""
    invoice = quote.invoice
    order = quote.storefront_request
    if order is not None and order.deposit_amount is not None:
        balance = order.balance_invoice
        paid = invoice.status == "paid" and balance is not None and balance.status == "paid"
        total = order.order_total or quote.total
    else:
        paid = invoice.status == "paid"
        total = invoice.amount
    return {
        "invoice_id": invoice.invoice_id, "amount": str(total), "status": invoice.status, "paid": paid,
        "quote_id": quote.id, "fee": charged_fee(invoice),
    }


FEE_NOTE = "Every invoice carries the SuoOps fee, including free or ₦0 work. Cancelling an invoice does not refund it."


def charged_fee(invoice) -> dict:
    """The fee the normal invoice path locked in when it created ``invoice``."""
    online = invoice.online_fee_kobo is not None
    kobo = invoice.online_fee_kobo if online else (invoice.platform_fee_kobo or 0)
    return {"kobo": kobo, "naira": str(Decimal(kobo) / 100), "paid_from": "online_payment" if online else "wallet"}


def fee_preview(db: Session, owner_id: int, amount: Decimal) -> dict:
    """What the next invoice for ``amount`` will cost, mirroring InvoiceService.create_invoice."""
    from app.utils.feature_gate import MIN_SALE_NAIRA, paid_this_month, platform_fee_kobo
    from app.utils.invoice_delivery import online_invoice_fee

    amount = Decimal(amount)
    paid_count = paid_this_month(db, owner_id)
    owner = db.get(User, owner_id)
    # Below the minimum sale the invoice is manual and pays the minimum wallet fee.
    online = bool(owner and owner.online_payments_active) and amount >= MIN_SALE_NAIRA
    if online:
        kobo = online_invoice_fee(int(amount * 100), paid_count=paid_count)
    else:
        kobo = platform_fee_kobo(amount, "manual", paid_count=paid_count)
    return {
        "kobo": kobo, "naira": str(Decimal(kobo) / 100), "paid_from": "online_payment" if online else "wallet",
        "note": FEE_NOTE,
    }


def unpaid_warning(state: dict | None) -> str | None:
    if state is None or state["paid"] or Decimal(state["amount"]) == 0:
        return None
    return (
        f"Invoice {state['invoice_id']} (₦{Decimal(state['amount']):,.2f}) is not fully paid yet. "
        "Collect the payment or follow up from Invoices."
    )


def add_note(db: Session, job: JobCard, note: str, actor_id: int | None) -> None:
    db.add(JobCardEvent(job_id=job.id, from_status=job.status, status=job.status, note=note, actor_user_id=actor_id))


# ── Quotes ────────────────────────────────────────────────────────────────────


def price_lines(lines: list[dict]) -> tuple[list[dict], Decimal]:
    """Normalise quote lines and total them. Customer-supplied parts always cost nothing."""
    priced: list[dict] = []
    total = Decimal("0")
    for line in lines:
        supplied = bool(line.get("customer_supplied"))
        price = (Decimal("0") if supplied else Decimal(str(line["unit_price"]))).quantize(Decimal("0.01"))
        quantity = int(line.get("quantity") or 1)
        priced.append({
            "description": line["description"], "kind": line.get("kind") or "other", "quantity": quantity,
            "unit_price": str(price), "customer_supplied": supplied,
        })
        total += price * quantity
    return priced, total


def kind_totals(lines: list[dict]) -> dict[str, str]:
    totals = {kind: Decimal("0.00") for kind in LINE_KINDS}
    for line in lines:
        totals[line.get("kind") or "other"] += Decimal(line["unit_price"]) * int(line["quantity"])
    return {kind: str(value) for kind, value in totals.items()}


def quote_expired(quote: Quote, today: dt.date | None = None) -> bool:
    return bool(
        quote.valid_until and quote.status in ("draft", "sent") and quote.valid_until < (today or lagos_today())
    )


def quote_state(quote: Quote) -> str:
    """The stored status, or ``expired`` for an undecided quote past its validity date."""
    return "expired" if quote_expired(quote) else quote.status


def invoice_lines(quote: Quote) -> list[dict]:
    """Invoice lines for every quote line, labelled with its kind.

    Customer-supplied parts and free lines stay on the invoice at ₦0 so the
    invoice is a full record of the job.
    """
    out = []
    for line in quote.lines:
        kind = line.get("kind")
        if line.get("customer_supplied"):
            prefix = "Parts (customer's own): "
        else:
            prefix = f"{KIND_LABELS[kind]}: " if kind in ("parts", "labour") else ""
        out.append({
            "description": f"{prefix}{line['description']}"[:200], "quantity": int(line["quantity"]),
            "unit_price": Decimal(line["unit_price"]), "product_id": None,
        })
    return out


def invoice_notes(quote: Quote, job: JobCard | None) -> str:
    parts = [f"From quote {quote_label(quote.quote_number)}"]
    if job is not None:
        parts[0] += f" for job {tag_label(job.tag_number)}"
    if quote.notes:
        parts.append(quote.notes)
    return (". ".join(parts) + ".")[:1000]


# ── Output ────────────────────────────────────────────────────────────────────


def _store(owner: User | None) -> dict:
    if owner is None:
        return {"name": "The business", "logo_url": None, "whatsapp_url": None}
    from app.api.routes_storefront import _PUBLIC_ASSET_TTL, _presign, _wa_url

    return {
        "name": owner.business_name or owner.name,
        "logo_url": _presign(owner.logo_url, expires_in=_PUBLIC_ASSET_TTL),
        "whatsapp_url": _wa_url(owner),
    }


def job_summary(job: JobCard) -> dict:
    return {
        "id": job.id, "tag": tag_label(job.tag_number), "tag_number": job.tag_number,
        "customer_name": job.customer_name, "customer_phone": job.customer_phone,
        "item_type": job.item_type, "item_description": job.item_description, "item_count": job.item_count,
        "identifiers": job.identifiers or [], "status": job.status, "status_label": LABELS[job.status],
        "promised_date": _iso(job.promised_date),
        "overdue": bool(
            job.promised_date and job.status in OPEN_STATUSES and job.status != "ready"
            and job.promised_date < lagos_today()
        ),
        "assigned_user_id": job.assigned_user_id, "created_at": _iso(job.created_at),
        "status_changed_at": _iso(job.status_changed_at),
    }


def quote_summary(quote: Quote) -> dict:
    return {
        "id": quote.id, "number": quote_label(quote.quote_number), "job_id": quote.job_id,
        "customer_name": quote.customer_name, "title": quote.title, "total": str(quote.total),
        "status": quote_state(quote), "valid_until": _iso(quote.valid_until), "created_at": _iso(quote.created_at),
        "decided_at": _iso(quote.decided_at), "invoice_id": quote.invoice.invoice_id if quote.invoice else None,
    }


def job_detail(db: Session, job: JobCard, photo_ids: list[int], staff: dict[int, str]) -> dict:
    from app.models.models import CustomerMeasurement

    quotes = db.query(Quote).filter(Quote.job_id == job.id, Quote.user_id == job.user_id).order_by(Quote.id).all()
    notes = None
    if job.contact_key:
        saved = db.query(CustomerMeasurement).filter_by(user_id=job.user_id, contact_key=job.contact_key).one_or_none()
        notes = saved.entries if saved else None
    previous = 0
    if job.contact_key:
        previous = db.query(func.count(JobCard.id)).filter(
            JobCard.user_id == job.user_id, JobCard.contact_key == job.contact_key, JobCard.id != job.id,
        ).scalar() or 0
    return {
        **job_summary(job),
        "customer_email": job.customer_email, "complaint": job.complaint, "condition_notes": job.condition_notes,
        "assigned_name": staff.get(job.assigned_user_id) if job.assigned_user_id else None,
        "public_url": job_url(job.public_token), "ready_notified_at": _iso(job.ready_notified_at),
        "next_statuses": list(TRANSITIONS[job.status]),
        "history": [
            {
                "status": event.status, "from_status": event.from_status, "label": LABELS[event.status],
                "note": event.note, "by": staff.get(event.actor_user_id) if event.actor_user_id else None,
                "at": _iso(event.created_at),
            }
            for event in job.events
        ],
        "photo_ids": photo_ids, "quotes": [quote_summary(q) for q in quotes],
        "invoice": invoice_state(invoiced) if (invoiced := job_invoice_quote(db, job)) else None,
        "approved_quote_id": next((q.id for q in reversed(quotes) if q.status == "approved"), None),
        "customer_notes": notes, "customer_previous_jobs": previous,
    }


def quote_detail(quote: Quote) -> dict:
    job = quote.job
    return {
        **quote_summary(quote),
        "customer_phone": quote.customer_phone, "customer_email": quote.customer_email,
        "lines": quote.lines, "totals": kind_totals(quote.lines), "notes": quote.notes,
        "sent_at": _iso(quote.sent_at), "decided_by": quote.decided_by, "decision_note": quote.decision_note,
        "public_url": quote_url(quote.public_token),
        "job": {"id": job.id, "tag": tag_label(job.tag_number), "status": job.status} if job else None,
        "storefront_request_id": quote.storefront_request_id,
    }


def job_public(db: Session, job: JobCard, owner: User | None) -> dict:
    """The customer's page: stage and dates only. No contact details, identifiers or internal notes."""
    current = job.status
    steps = []
    if current != "cancelled":
        # Waiting for approval sits between checking the problem and the work itself.
        reached = PUBLIC_STEPS.index(current if current in PUBLIC_STEPS else "diagnosing")
        steps = [{"key": key, "label": LABELS[key], "done": i <= reached} for i, key in enumerate(PUBLIC_STEPS)]
    open_quote = (
        db.query(Quote)
        .filter(Quote.job_id == job.id, Quote.user_id == job.user_id, Quote.status.in_(("sent", "approved")))
        .order_by(Quote.id.desc())
        .first()
    )
    return {
        "store": _store(owner), "tag": tag_label(job.tag_number), "item_type": job.item_type,
        "item_description": job.item_description, "item_count": job.item_count,
        "status": current, "status_label": LABELS[current], "steps": steps,
        "promised_date": _iso(job.promised_date), "received_at": _iso(job.created_at),
        "updated_at": _iso(job.status_changed_at),
        "history": [
            {"status": event.status, "label": LABELS[event.status], "at": _iso(event.created_at)}
            for event in job.events if event.status != event.from_status
        ],
        "quote_url": (
            quote_url(open_quote.public_token) if open_quote and quote_state(open_quote) != "expired" else None
        ),
    }


def quote_public(quote: Quote, owner: User | None) -> dict:
    state = quote_state(quote)
    first_name = (quote.customer_name or "").split(" ")[0][:40] or None
    return {
        "store": _store(owner), "number": quote_label(quote.quote_number), "title": quote.title,
        "customer_first_name": first_name,
        "lines": [
            {
                "description": line["description"], "kind": line["kind"], "quantity": line["quantity"],
                "unit_price": line["unit_price"], "customer_supplied": line["customer_supplied"],
                "amount": str(Decimal(line["unit_price"]) * int(line["quantity"])),
            }
            for line in quote.lines
        ],
        "totals": kind_totals(quote.lines), "total": str(quote.total), "notes": quote.notes,
        "valid_until": _iso(quote.valid_until), "status": state, "decided_at": _iso(quote.decided_at),
        "can_decide": state == "sent", "created_at": _iso(quote.created_at),
        "job_tag": tag_label(quote.job.tag_number) if quote.job else None,
    }


# ── Messages ──────────────────────────────────────────────────────────────────


def _template(phone: str | None, store: str, summary: str, url: str) -> bool:
    name = settings.WHATSAPP_TEMPLATE_JOB_UPDATE
    if not (name and phone and settings.WHATSAPP_API_KEY):
        return False
    try:
        from app.core.whatsapp import get_whatsapp_client
        from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

        if not can_send_whatsapp(priority=True):
            return False
        params = [store[:60], summary[:300], url]
        components = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}]
        ok = bool(get_whatsapp_client().send_template(
            phone, name, settings.WHATSAPP_TEMPLATE_LANGUAGE or "en", components,
        ))
        if ok:
            record_whatsapp_send(priority=True)
        return ok
    except Exception:  # noqa: BLE001 - fall back to email
        logger.exception("Job template send failed")
        return False


def notify_customer(
    phone: str | None, email: str | None, store: str, message: str, summary: str, url: str, subject: str,
) -> bool:
    """WhatsApp inside the free 24-hour window → approved template (``summary`` only) → email."""
    from app.services import storefront_orders as orders

    chat = f"{message}\n\n{url}"
    if orders.whatsapp_if_open(phone, chat):
        return True
    if _template(phone, store, summary, url):
        return True
    if not email:
        return False
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    try:
        return bool(send_smtp_email(email, subject, None, chat))
    except EmailOutcomeUnknown:
        return True
    except Exception:  # noqa: BLE001 - never fail the business's action over a customer email
        logger.exception("Job customer email failed")
        return False


def store_name(owner: User | None) -> str:
    return (owner.business_name or owner.name or "The business") if owner else "The business"


def notify_ready(job_id: int) -> None:
    """Background: tell the customer their item is ready. Claimed once so it never repeats."""
    from sqlalchemy import update

    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        now = dt.datetime.now(dt.UTC)
        claimed = db.execute(
            update(JobCard)
            .where(JobCard.id == job_id, JobCard.status == "ready", JobCard.ready_notified_at.is_(None))
            .values(ready_notified_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
        if claimed != 1:
            return
        job = db.get(JobCard, job_id)
        owner = db.get(User, job.user_id)
        store = store_name(owner)
        item = job.item_description
        message = f"Good news from {store}: your {item} ({tag_label(job.tag_number)}) is ready for collection."
        notify_customer(
            job.customer_phone, job.customer_email, store, message,
            f"Your {item} ({tag_label(job.tag_number)}) is ready for collection.",
            job_url(job.public_token), f"Your {item} is ready",
        )
    except Exception:  # noqa: BLE001
        logger.exception("Job ready notification failed")
    finally:
        db.close()


def notify_quote(quote_id: int) -> None:
    """Background: send the customer their quote link."""
    from app.db.session import SessionLocal

    db = SessionLocal()
    try:
        quote = db.get(Quote, quote_id)
        if quote is None or quote.status != "sent":
            return
        owner = db.get(User, quote.user_id)
        store = store_name(owner)
        number = quote_label(quote.quote_number)
        message = (
            f"{store} sent you quote {number} for ₦{quote.total:,.2f}. "
            "Open the link to see the details and approve or decline it."
        )
        notify_customer(
            quote.customer_phone, quote.customer_email, store, message,
            f"Quote {number} for ₦{quote.total:,.2f} is ready for your approval.",
            quote_url(quote.public_token), f"Quote {number} from {store}",
        )
    except Exception:  # noqa: BLE001
        logger.exception("Quote notification failed")
    finally:
        db.close()


def notify_owner_decision(quote_id: int) -> None:
    """Background: tell the business the customer approved or declined a quote."""
    from app.db.session import SessionLocal
    from app.services import storefront_orders as orders

    db = SessionLocal()
    try:
        quote = db.get(Quote, quote_id)
        if quote is None or quote.status not in ("approved", "declined"):
            return
        owner = db.get(User, quote.user_id)
        if owner is None:
            return
        number = quote_label(quote.quote_number)
        verb = "approved" if quote.status == "approved" else "declined"
        message = f"{quote.customer_name} {verb} quote {number} (₦{quote.total:,.2f})."
        if quote.decision_note:
            message += f"\nTheir note: {quote.decision_note}"
        message += f"\n\nOpen it: {_frontend()}/dashboard/quotes/{quote.id}"
        orders.notify_seller(
            owner.email, owner.phone if owner.phone_verified else None, f"Quote {number} {verb}", message,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Quote decision notification failed")
    finally:
        db.close()

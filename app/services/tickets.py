"""Event tickets: sale windows, idempotent issuance on payment, and atomic check-in.

A product becomes an event ticket when the seller adds a ``TicketEvent`` for it.
Its stock is the remaining capacity. When an invoice containing it is paid, one
``EventTicket`` per unit is issued with an unguessable code. ``(invoice, product,
seq)`` is unique, so issuing again for the same invoice never adds tickets.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
from collections import defaultdict
from collections.abc import Iterable

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.models.inventory_models import Product, StockMovement, StockMovementType
from app.models.models import Invoice, InvoiceLine, StorefrontOrderEscrow, StorefrontRequest
from app.models.ticket_models import EventTicket, TicketEvent

logger = logging.getLogger(__name__)

LAGOS = ZoneInfo("Africa/Lagos")
# Crockford base32: no I, L, O or U, so codes read aloud or typed stay unambiguous.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 20  # 100 bits of randomness
# Without an end time an event stops being listed this long after it starts.
DEFAULT_LENGTH = dt.timedelta(hours=12)
# An unpaid checkout keeps its seats this long so a buyer paying now isn't oversold.
SEAT_HOLD = dt.timedelta(minutes=30)
VOID_ESCROW = ("refunded", "refund_pending", "canceled")


def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def normalize_code(raw: str | None) -> str | None:
    """Accept a bare code, a dashed code or a scanned ticket URL."""
    if not raw:
        return None
    text = raw.strip().rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0].upper()
    text = re.sub(r"[^0-9A-Z]", "", text).translate(str.maketrans("OIL", "011"))
    return text if len(text) == CODE_LENGTH and all(c in ALPHABET for c in text) else None


def display_code(code: str) -> str:
    return "-".join(code[i:i + 4] for i in range(0, len(code), 4))


def ticket_url(code: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/ticket/{code}"


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.UTC)


def ends_at(event: TicketEvent) -> dt.datetime:
    return _aware(event.ends_at) if event.ends_at else _aware(event.starts_at) + DEFAULT_LENGTH


def lagos_label(value: dt.datetime) -> str:
    return _aware(value).astimezone(LAGOS).strftime("%a %d %b %Y, %I:%M %p")


def sale_state(event: TicketEvent, product: Product, now: dt.datetime | None = None) -> str:
    """on_sale | sold_out | started | ended."""
    now = now or dt.datetime.now(dt.UTC)
    if now >= ends_at(event):
        return "ended"
    if now >= _aware(event.starts_at):
        return "started"
    if product.track_stock and product.quantity_in_stock <= 0:
        return "sold_out"
    return "on_sale"


def events_for_products(db: Session, product_ids: Iterable[int]) -> dict[int, TicketEvent]:
    ids = list(set(product_ids))
    if not ids:
        return {}
    return {e.product_id: e for e in db.query(TicketEvent).filter(TicketEvent.product_id.in_(ids))}


def public_event(event: TicketEvent | None, product: Product, now: dt.datetime | None = None) -> dict | None:
    if event is None:
        return None
    return {
        "starts_at": _aware(event.starts_at).isoformat(),
        "ends_at": _aware(event.ends_at).isoformat() if event.ends_at else None,
        "starts_label": lagos_label(event.starts_at),
        "venue": event.venue,
        "online": bool(event.online_url),
        "sale_state": sale_state(event, product, now),
    }


def held_seats(
    db: Session, product_id: int, now: dt.datetime | None = None, *, exclude_invoice_id: int | None = None,
) -> int:
    """Seats in recent unpaid checkouts, or ones whose buyer says they paid (stock drops only once paid).

    A pending invoice holds its seats for ``SEAT_HOLD`` after it was created or after the
    buyer last started paying it (``seats_held_at``).
    """
    since = (now or dt.datetime.now(dt.UTC)) - SEAT_HOLD
    query = (
        db.query(func.coalesce(func.sum(InvoiceLine.quantity), 0))
        .join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .filter(
            InvoiceLine.product_id == product_id, Invoice.invoice_type == "revenue",
            or_(
                and_(Invoice.status == "pending", or_(Invoice.created_at >= since, Invoice.seats_held_at >= since)),
                Invoice.status == "awaiting_confirmation",
            ),
        )
    )
    if exclude_invoice_id is not None:
        query = query.filter(Invoice.id != exclude_invoice_id)
    return int(query.scalar() or 0)


def check_cart(
    db: Session, products: dict[int, Product], quantities: dict[int, int] | None = None,
    now: dt.datetime | None = None,
) -> None:
    """Refuse checkout for events that have started or whose seats are all paid for or held.

    The event's product row is locked so two buyers can't both take the last seat.
    """
    events = events_for_products(db, products)
    for product_id, event in events.items():
        product = products[product_id]
        if sale_state(event, product, now) in ("started", "ended"):
            raise HTTPException(409, f"{product.name}: ticket sales have closed.")
        wanted = (quantities or {}).get(product_id, 0)
        if not product.track_stock or wanted <= 0:
            continue
        db.query(Product.id).filter(Product.id == product_id).with_for_update().one()
        db.refresh(product, ["quantity_in_stock"])
        left = product.quantity_in_stock - held_seats(db, product_id, now)
        if wanted > left:
            raise HTTPException(
                409,
                f"{product.name}: sold out." if left <= 0 else f"{product.name}: only {left} ticket(s) left.",
            )


SOLD_OUT_WHILE_WAITING = "Sorry — this event sold out while your order was waiting. You have not been charged."
SOLD_OUT_BEFORE_TRANSFER = (
    "Sorry — this event sold out while your order was waiting. Please don't send a transfer; "
    "if you already did, contact the seller for a refund."
)


def hold_for_payment(
    db: Session, invoice: Invoice, now: dt.datetime | None = None, *, commit: bool = True,
    message: str = SOLD_OUT_WHILE_WAITING,
) -> None:
    """Re-check event capacity when a buyer starts paying a pending invoice, then re-hold its seats.

    A checkout only holds seats for ``SEAT_HOLD``; after that they may be resold. Refuse
    to start a payment that could no longer be honoured, so nobody pays for a seat that
    isn't there.
    """
    if invoice.status != "pending" or getattr(invoice, "invoice_type", "revenue") != "revenue":
        return
    from app.services import stays

    # Stays hold dates the same way: re-check them and refresh the hold (409 if lost).
    stays.hold_for_payment(db, invoice, now, commit=commit, message=stays.hold_message(message))
    bought = _purchases(db, invoice)
    if not bought:
        return
    event_products = sorted(
        pid for (pid,) in db.query(TicketEvent.product_id).filter(
            TicketEvent.user_id == invoice.issuer_id, TicketEvent.product_id.in_(list(bought)),
        )
    )
    if not event_products:
        return
    now = now or dt.datetime.now(dt.UTC)
    products = (
        db.query(Product).filter(Product.id.in_(event_products), Product.user_id == invoice.issuer_id)
        .order_by(Product.id).populate_existing().with_for_update().all()
    )
    for product in products:
        if not product.track_stock:
            continue
        needed = bought[product.id] - _recorded_sales(db, invoice, product.id)
        if needed <= 0:
            continue
        left = product.quantity_in_stock - held_seats(db, product.id, now, exclude_invoice_id=invoice.id)
        if needed > left:
            if commit:
                db.rollback()
            raise HTTPException(409, message)
    invoice.seats_held_at = now
    if commit:
        db.commit()
    else:
        db.flush()


# ── Issuance ──────────────────────────────────────────────────────────────────


def _deposit_order(db: Session, invoice: Invoice) -> StorefrontRequest | None:
    return db.query(StorefrontRequest).filter_by(balance_invoice_id=invoice.id).first()


def _purchases(db: Session, invoice: Invoice) -> dict[int, int]:
    """Quantity bought per product. A deposit order's items count when its balance is paid."""
    bought: dict[int, int] = defaultdict(int)
    for line in invoice.lines:
        if line.product_id:
            bought[line.product_id] += int(line.quantity or 0)
    if not bought:
        order = _deposit_order(db, invoice)
        for line in (order.lines if order else []) or []:
            if line.get("product_id"):
                bought[int(line["product_id"])] += int(line.get("quantity") or 0)
    return bought


def _insert_ticket(db: Session, invoice: Invoice, event: TicketEvent, seq: int, holder: str) -> EventTicket | None:
    for _ in range(3):
        ticket = EventTicket(
            user_id=invoice.issuer_id, event_id=event.id, product_id=event.product_id, invoice_id=invoice.id,
            seq=seq, code=new_code(), holder_name=holder,
        )
        try:
            with db.begin_nested():
                db.add(ticket)
            return ticket
        except IntegrityError:
            taken = db.query(EventTicket.id).filter_by(
                invoice_id=invoice.id, product_id=event.product_id, seq=seq,
            ).first()
            if taken:  # another worker issued this seat first
                return None
    raise RuntimeError("Could not generate a unique ticket code")


def _recorded_sales(db: Session, invoice: Invoice, product_id: int) -> int:
    """Units of this product whose stock this invoice already deducted."""
    return -int(
        db.query(func.coalesce(func.sum(StockMovement.quantity), 0)).filter(
            StockMovement.product_id == product_id,
            StockMovement.movement_type == StockMovementType.SALE,
            StockMovement.reference_type == "invoice",
            StockMovement.reference_id == invoice.invoice_id,
        ).scalar() or 0
    )


def _seats_for(db: Session, invoice: Invoice, product_id: int, wanted: int) -> int:
    """Seats this invoice may have, re-checked under a lock on the event's product row.

    Paying deducts stock, so the seats this invoice paid for are its recorded sale
    movements. Units with no movement (the payment-time deduction found too few seats)
    take whatever seats are still left; the rest are not issued.
    """
    product = (
        db.query(Product).filter(Product.id == product_id, Product.user_id == invoice.issuer_id)
        .populate_existing().with_for_update().first()
    )
    if product is None or not product.track_stock:
        return wanted
    recorded = _recorded_sales(db, invoice, product_id)
    missing = wanted - recorded
    if missing <= 0:
        return wanted
    take = min(missing, max(product.quantity_in_stock, 0))
    if take > 0:
        from app.services.inventory import build_inventory_service

        build_inventory_service(db, invoice.issuer_id).record_sale(
            product_id=product_id, quantity=take, unit_price=product.selling_price,
            reference_id=invoice.invoice_id, commit=False,
        )
    return max(recorded, 0) + take


def _report_oversold(invoice: Invoice, short: dict[str, int]) -> None:
    """Tell the seller once that a paid buyer got fewer tickets than they paid for."""
    logger.warning("Event over capacity on invoice %s; tickets not issued: %s", invoice.invoice_id, short)
    try:
        from app.db.redis_client import get_redis_client

        if not get_redis_client().set(f"tickets:oversold:{invoice.invoice_id}", "1", nx=True, ex=7 * 86400):
            return
    except Exception:  # noqa: BLE001 - fail open: telling the seller matters more than a duplicate
        pass
    from app.services.storefront_orders import notify_seller

    issuer = invoice.issuer
    detail = ", ".join(f"{count} × {name}" for name, count in short.items())
    message = (
        f"Invoice {invoice.invoice_id} was paid after your event sold out, so {detail} "
        "could not be issued. Please refund the buyer for the missing ticket(s) or add capacity."
    )
    try:
        notify_seller(
            issuer.email if issuer else None, issuer.phone if issuer else None,
            f"Event sold out — refund needed for {invoice.invoice_id}", message,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Over-capacity notification failed for invoice %s", invoice.invoice_id)


def issue_for_invoice(db: Session, invoice: Invoice, *, notify: bool = True) -> list[EventTicket]:
    """Issue any missing tickets for a paid invoice. Safe to call repeatedly or concurrently."""
    if invoice.status != "paid" or getattr(invoice, "invoice_type", "revenue") != "revenue":
        return []
    bought = _purchases(db, invoice)
    events = {
        e.product_id: e for e in db.query(TicketEvent).filter(
            TicketEvent.user_id == invoice.issuer_id, TicketEvent.product_id.in_(list(bought)),
        )
    } if bought else {}
    if not events:
        return []
    holder = ((invoice.customer.name if invoice.customer else None) or "Guest").strip()[:120] or "Guest"
    existing = {
        (product_id, seq) for product_id, seq in db.query(EventTicket.product_id, EventTicket.seq)
        .filter(EventTicket.invoice_id == invoice.id)
    }
    issued: list[EventTicket] = []
    short: dict[str, int] = {}
    for product_id, event in events.items():
        wanted = bought[product_id]
        if all((product_id, seq) in existing for seq in range(1, wanted + 1)):
            continue
        seats = _seats_for(db, invoice, product_id, wanted)
        if seats < wanted:
            short[event.product.name if event.product else f"product {product_id}"] = wanted - seats
        for seq in range(1, seats + 1):
            if (product_id, seq) in existing:
                continue
            ticket = _insert_ticket(db, invoice, event, seq, holder)
            if ticket is not None:
                issued.append(ticket)
    db.commit()
    if short:
        _report_oversold(invoice, short)
    if issued:
        logger.info("Issued %d ticket(s) for invoice %s", len(issued), invoice.invoice_id)
        if notify:
            try:
                _notify_buyer(db, invoice, issued)
            except Exception:  # noqa: BLE001 - tickets stay reachable from the invoice page
                logger.exception("Ticket notification failed for invoice %s", invoice.invoice_id)
    return issued


def issue_safely(db: Session, invoice: Invoice) -> None:
    """Payment-hook wrapper: ticketing must never block a payment from completing."""
    try:
        issue_for_invoice(db, invoice)
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("Ticket issuance failed for invoice %s; it is retried on the next read", invoice.invoice_id)


def has_tickets(db: Session | None, invoice: Invoice) -> bool:
    """Whether a paid invoice bought event tickets (lets the pay page show them)."""
    if db is None or invoice.status != "paid":
        return False
    bought = _purchases(db, invoice)
    return bool(bought) and db.query(TicketEvent.id).filter(TicketEvent.product_id.in_(bought)).first() is not None


def tickets_for_invoice(db: Session, invoice: Invoice) -> list[EventTicket]:
    issue_safely(db, invoice)
    return (
        db.query(EventTicket).filter(EventTicket.invoice_id == invoice.id)
        .order_by(EventTicket.event_id, EventTicket.seq).all()
    )


def sync_event(db: Session, event: TicketEvent) -> int:
    """Issue tickets any paid invoice for this event is still missing (self-healing)."""
    sold = dict(
        db.query(Invoice.id, func.sum(InvoiceLine.quantity))
        .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
        .filter(
            Invoice.issuer_id == event.user_id, Invoice.status == "paid",
            InvoiceLine.product_id == event.product_id,
        )
        .group_by(Invoice.id).all()
    )
    deposits = (
        db.query(StorefrontRequest).join(Invoice, Invoice.id == StorefrontRequest.balance_invoice_id)
        .filter(StorefrontRequest.user_id == event.user_id, Invoice.status == "paid").all()
    )
    for order in deposits:
        qty = sum(int(line.get("quantity") or 0) for line in order.lines or []
                  if line.get("product_id") == event.product_id)
        if qty:
            sold[order.balance_invoice_id] = qty
    if not sold:
        return 0
    have = dict(
        db.query(EventTicket.invoice_id, func.count(EventTicket.id))
        .filter(EventTicket.event_id == event.id, EventTicket.invoice_id.in_(list(sold)))
        .group_by(EventTicket.invoice_id).all()
    )
    created = 0
    for invoice_id, qty in sold.items():
        if have.get(invoice_id, 0) < int(qty or 0):
            invoice = db.get(Invoice, invoice_id)
            if invoice is not None:
                created += len(issue_for_invoice(db, invoice))
    return created


def _notify_buyer(db: Session, invoice: Invoice, issued: list[EventTicket]) -> None:
    from app.services.storefront_orders import whatsapp_if_open
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    order = db.query(StorefrontRequest).filter(
        (StorefrontRequest.invoice_id == invoice.id) | (StorefrontRequest.balance_invoice_id == invoice.id),
    ).first()
    customer = invoice.customer
    email = (customer.email if customer else None) or (order.customer_email if order else None)
    phones = [p for p in (order.whatsapp_updates_to if order else None, customer.phone if customer else None) if p]
    store = (invoice.issuer.business_name or invoice.issuer.name) if invoice.issuer else "the organiser"
    by_event: dict[int, list[EventTicket]] = defaultdict(list)
    for ticket in issued:
        by_event[ticket.event_id].append(ticket)
    blocks = []
    for tickets in by_event.values():
        event = tickets[0].event
        where = event.venue or "Online — the link is on your ticket"
        links = "\n".join(ticket_url(t.code) for t in tickets)
        blocks.append(f"{event.product.name}\n{lagos_label(event.starts_at)} (Lagos time)\n{where}\n{links}")
    count = len(issued)
    message = (
        f"Your {count} ticket{'s' if count != 1 else ''} from {store}. "
        "Show the QR code on each ticket at the entrance:\n\n" + "\n\n".join(blocks)
    )
    for phone in dict.fromkeys(phones):
        if whatsapp_if_open(phone, message):
            break
    if email:
        try:
            send_smtp_email(email, f"Your tickets from {store}", None, message)
        except EmailOutcomeUnknown:
            logger.warning("Ticket email outcome unknown for invoice %s", invoice.invoice_id)


# ── Status and check-in ───────────────────────────────────────────────────────


def _void_invoices(db: Session, invoice_ids: Iterable[int]) -> set[int]:
    ids = list(set(invoice_ids))
    if not ids:
        return set()
    unpaid = {i for (i,) in db.query(Invoice.id).filter(Invoice.id.in_(ids), Invoice.status != "paid")}
    refunded = {
        i for (i,) in db.query(StorefrontOrderEscrow.invoice_id)
        .filter(StorefrontOrderEscrow.invoice_id.in_(ids), StorefrontOrderEscrow.status.in_(VOID_ESCROW))
    }
    return unpaid | refunded


def status_of(ticket: EventTicket, void: bool) -> str:
    if void:
        return "void"
    return "checked_in" if ticket.checked_in_at else "valid"


def ticket_status(db: Session, ticket: EventTicket) -> str:
    return status_of(ticket, ticket.invoice_id in _void_invoices(db, [ticket.invoice_id]))


def first_name(name: str | None) -> str:
    return (name or "").strip().split(" ")[0][:40] or "Guest"


def _iso(value: dt.datetime | None) -> str | None:
    return _aware(value).isoformat() if value else None


def check_in(db: Session, owner_id: int, user_id: int, event: TicketEvent, raw_code: str) -> dict:
    """valid (now checked in) | already_used | wrong_event | void | not_found.

    The conditional UPDATE makes check-in atomic: of two simultaneous scans only
    one changes the row; the other sees ``already_used``.
    """
    code = normalize_code(raw_code)
    ticket = db.query(EventTicket).filter_by(code=code, user_id=owner_id).one_or_none() if code else None
    if ticket is None:
        return {"result": "not_found"}
    info = {"holder_name": ticket.holder_name, "code": display_code(ticket.code), "seq": ticket.seq}
    if ticket.event_id != event.id:
        return {"result": "wrong_event", **info, "event_name": ticket.event.product.name}
    if ticket_status(db, ticket) == "void":
        return {"result": "void", **info}
    now = dt.datetime.now(dt.UTC)
    changed = db.execute(
        update(EventTicket)
        .where(EventTicket.id == ticket.id, EventTicket.checked_in_at.is_(None))
        .values(checked_in_at=now, checked_in_by_user_id=user_id)
        .execution_options(synchronize_session=False)
    ).rowcount
    db.commit()
    db.refresh(ticket)
    if changed != 1:
        return {"result": "already_used", **info, "checked_in_at": _iso(ticket.checked_in_at)}
    return {"result": "valid", **info, "checked_in_at": _iso(ticket.checked_in_at)}


def undo_check_in(db: Session, owner_id: int, event: TicketEvent, raw_code: str) -> dict:
    """Reverse a mistaken check-in so the ticket can be scanned again: undone | not_checked_in | not_found."""
    code = normalize_code(raw_code)
    ticket = (
        db.query(EventTicket).filter_by(code=code, user_id=owner_id, event_id=event.id).one_or_none()
        if code else None
    )
    if ticket is None:
        return {"result": "not_found"}
    info = {"holder_name": ticket.holder_name, "code": display_code(ticket.code), "seq": ticket.seq}
    if ticket.checked_in_at is None:
        return {"result": "not_checked_in", **info}
    ticket.checked_in_at = None
    ticket.checked_in_by_user_id = None
    db.commit()
    return {"result": "undone", **info}


def attendees(db: Session, event: TicketEvent) -> list[dict]:
    tickets = (
        db.query(EventTicket).filter(EventTicket.event_id == event.id)
        .order_by(EventTicket.created_at, EventTicket.id).all()
    )
    void = _void_invoices(db, (t.invoice_id for t in tickets))
    invoices = {i.id: i for i in db.query(Invoice).filter(Invoice.id.in_({t.invoice_id for t in tickets}))} \
        if tickets else {}
    rows = []
    for t in tickets:
        invoice = invoices.get(t.invoice_id)
        customer = invoice.customer if invoice else None
        rows.append({
            "code": display_code(t.code),
            "holder_name": t.holder_name,
            "phone": customer.phone if customer else None,
            "email": customer.email if customer else None,
            "invoice_id": invoice.invoice_id if invoice else None,
            "seq": t.seq,
            "status": status_of(t, t.invoice_id in void),
            "issued_at": _iso(t.created_at),
            "checked_in_at": _iso(t.checked_in_at),
        })
    return rows

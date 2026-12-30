"""Repeat orders: daily, weekly, every-2-weeks or monthly standing orders.

A buyer asks for a repeat at checkout (items marked "allow repeat"), or the seller
sets one up for a regular customer. On each run date (Lagos) the beat task prices
the repeat at today's prices and creates that cycle's order AND its invoice through
the normal fee-charging invoice path (wallet fee, or the online fee on payment), then
sends the invoice to the buyer. If the invoice can't be created (wallet too low, no
bank details...) nothing is created: the repeat pauses and the seller is told.
The buyer's private link (``/repeat/{token}``) can skip the next order or stop;
the token only ever reaches that one repeat.

Anyone can check out, so a buyer-started repeat is ``pending`` and never runs (never
charges the seller) until the seller vouches for it: by issuing the invoice for its
first request (manual stores) or when its first online checkout is paid. Declining,
cancelling or letting that first order lapse stops it.
"""

from __future__ import annotations

import asyncio
import calendar
import datetime as dt
import logging
import re
from decimal import Decimal

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.models.inventory_models import Product
from app.models.models import Invoice, StorefrontRequest, User
from app.models.repeat_models import RepeatOrder
from app.services import storefront_orders as orders
from app.services.item_options import OptionError, has_config, price_item

logger = logging.getLogger(__name__)

INTERVALS = ("daily", "weekly", "biweekly", "monthly")
INTERVAL_LABELS = {
    "daily": "every day", "weekly": "every week", "biweekly": "every 2 weeks", "monthly": "every month",
}
FEE_NOTE = "Each repeat creates an invoice. Its SuoOps fee is charged when it's created; cancelling doesn't refund it."
MAX_PER_CUSTOMER = 5
PENDING_NOTE = "Starts when you send the first invoice."
# A buyer-started repeat whose first order is never invoiced/paid in this window stops.
FIRST_REQUEST_TTL = dt.timedelta(hours=72)  # matches storefront request expiry
RUN_HOUR = 7  # Lagos: new repeat orders go out from 7am, never overnight.
_REFILL = re.compile(r"\b(gas|cylinder|refill|water|sachet|dispenser|bottle)s?\b", re.I)


class RepeatError(ValueError):
    """A repeat can't be set up or priced; shown to the user as-is."""


def lagos_now() -> dt.datetime:
    return dt.datetime.now(orders._lagos())


def next_date(interval: str, after: dt.date, anchor_day: int) -> dt.date:
    if interval == "daily":
        return after + dt.timedelta(days=1)
    if interval == "weekly":
        return after + dt.timedelta(days=7)
    if interval == "biweekly":
        return after + dt.timedelta(days=14)
    year, month = (after.year + 1, 1) if after.month == 12 else (after.year, after.month + 1)
    return dt.date(year, month, min(anchor_day, calendar.monthrange(year, month)[1]))


def _store_name(owner: User | None) -> str:
    return (owner.business_name or owner.name or "the seller") if owner else "the seller"


def repeat_url(token: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/repeat/{token}"


def stored_items(items) -> list[dict]:
    """Keep the buyer's picks (not prices) so each run is priced fresh. Photos aren't repeated."""
    out = []
    for item in items:
        get = item.get if isinstance(item, dict) else lambda key, _i=item: getattr(_i, key, None)
        out.append({
            "product_id": int(get("product_id")),
            "quantity": int(get("quantity")),
            "options": [_plain(pick) for pick in get("options") or []],
            "answers": [_plain(answer) for answer in get("answers") or []],
        })
    return out


def _plain(value) -> dict:
    return value if isinstance(value, dict) else value.model_dump()


def price_lines(
    db, owner_id: int, items: list[dict], *, store_only: bool, today: dt.date | None = None,
) -> tuple[list[dict], Decimal, list[str]]:
    """Price repeat items now. Items that can't be priced are left out and named in ``skipped``.

    ``store_only`` (buyer-started repeats) also needs the item to still allow repeats.
    """
    from app.api.routes_storefront import _storefront_price

    ids = [item["product_id"] for item in items]
    products = {
        p.id: p for p in db.query(Product).filter(
            Product.user_id == owner_id, Product.id.in_(ids), Product.is_active.is_(True),
        )
    } if ids else {}
    lines: list[dict] = []
    skipped: list[str] = []
    total = Decimal("0")
    pack = Decimal("0")
    for item in items:
        product = products.get(item["product_id"])
        if product is None or product.fulfilment_type == "stay" or (store_only and not product.allow_repeat):
            skipped.append(product.name if product else "An item no longer sold")
            continue
        if product.track_stock and product.quantity_in_stock < item["quantity"]:
            skipped.append(f"{product.name} (out of stock)")
            continue
        price = _storefront_price(product)
        description, extra = product.name, {}
        if has_config(product):
            answers = _fresh_answers(product, item.get("answers") or [], today)
            try:
                priced = price_item(product, item.get("options") or [], answers, today=today)
            except OptionError:
                skipped.append(f"{product.name} (options changed)")
                continue
            price += priced.add_on
            description, extra = priced.describe(product.name), priced.snapshot()
        lines.append({
            "description": description, "quantity": item["quantity"], "unit_price": price,
            "product_id": product.id, **extra,
        })
        total += price * item["quantity"]
        cat_pack = getattr(getattr(product, "category", None), "pack_price", None)
        if cat_pack and Decimal(cat_pack) > pack:
            pack = Decimal(cat_pack)
    if lines and pack > 0:
        lines.append({"description": "Packaging", "quantity": 1, "unit_price": pack, "product_id": None})
        total += pack
    return lines, total, skipped


def _fresh_answers(product, answers: list[dict], today: dt.date | None) -> list[dict]:
    """Drop date answers already in the past: an old event date can't repeat."""
    today = today or lagos_now().date()
    kinds = {q.get("id"): q.get("type") for q in product.checkout_questions or []}
    out = []
    for answer in answers:
        if kinds.get(answer.get("question_id")) == "date":
            try:
                if dt.date.fromisoformat(str(answer.get("value"))) < today:
                    continue
            except ValueError:
                continue
        out.append(answer)
    return out


def create(
    db, owner_id: int, *, customer_name: str, customer_phone: str | None, customer_email: str | None,
    delivery_address: str | None, fulfilment_method: str | None, items: list[dict], interval: str,
    source: str, first_run_on: dt.date, started_request: StorefrontRequest | None = None,
    first_invoice: Invoice | None = None,
) -> RepeatOrder:
    if interval not in INTERVALS:
        raise RepeatError("Choose daily, weekly, every 2 weeks or monthly.")
    if not (customer_phone or customer_email):
        raise RepeatError("Add the customer's WhatsApp number or email so they get each repeat invoice.")
    contact = RepeatOrder.customer_phone == customer_phone if customer_phone else (
        RepeatOrder.customer_email == customer_email
    )
    active = db.query(RepeatOrder.id).filter(
        RepeatOrder.user_id == owner_id, RepeatOrder.status != "stopped", contact,
    ).count()
    if active >= MAX_PER_CUSTOMER:
        raise RepeatError("This customer already has the most repeat orders allowed. Stop one first.")
    repeat = RepeatOrder(
        user_id=owner_id, customer_name=customer_name[:100], customer_phone=customer_phone,
        customer_email=customer_email, delivery_address=delivery_address, fulfilment_method=fulfilment_method,
        items=stored_items(items), interval=interval, anchor_day=first_run_on.day, next_run_on=first_run_on,
        status="active" if source == "seller" else "pending", token=orders.new_token(), source=source,
        first_invoice_id=getattr(first_invoice, "id", None),
    )
    db.add(repeat)
    db.flush()
    if started_request is not None:
        started_request.repeat_order_id = repeat.id
        started_request.repeat_run_on = lagos_now().date()
        repeat.last_request_id = repeat.first_request_id = started_request.id
    return repeat


def start_from_checkout(
    db, owner: User, payload, *, request: StorefrontRequest | None = None, invoice: Invoice | None = None,
) -> RepeatOrder:
    """Buyer chose "repeat" at checkout: this order is the first; the next is one interval from today.

    The repeat stays ``pending`` until ``request`` is invoiced by the seller or ``invoice`` is paid.
    """
    if request is None and invoice is None:
        raise RepeatError("A repeat needs its first order.")
    today = lagos_now().date()
    return create(
        db, owner.id, customer_name=payload.customer_name.strip(),
        customer_phone=(getattr(payload, "customer_phone", None) or "").strip() or None,
        customer_email=getattr(payload, "customer_email", None),
        delivery_address=getattr(payload, "delivery_address", None) or None,
        fulfilment_method=request.fulfilment_method if request is not None else None,
        items=payload.items, interval=payload.repeat_interval, source="store",
        first_run_on=next_date(payload.repeat_interval, today, today.day), started_request=request,
        first_invoice=invoice,
    )


def summary(lines: list[dict]) -> str:
    return ", ".join(f"{line['quantity']} × {line['description']}" for line in lines if line.get("product_id"))


def pay_url(invoice_id: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/pay/{invoice_id}"


def buyer_message(repeat: RepeatOrder, store: str, lines: list[dict], total: Decimal, invoice_id: str) -> str:
    items = summary(lines)
    if _REFILL.search(items):
        opening = f"Running low? Your usual order from {store} is on its way: {items}."
    else:
        opening = f"Your repeat order from {store} is ready: {items}."
    return (
        f"{opening}\nInvoice {invoice_id}: ₦{total:,.2f} at today's prices. Pay here: {pay_url(invoice_id)}\n"
        f"Skip the next one or stop repeats: {repeat_url(repeat.token)}"
    )


def fee_preview(db, owner_id: int, amount: Decimal) -> dict:
    """What one cycle's invoice for ``amount`` will cost, mirroring InvoiceService.create_invoice."""
    from app.utils.feature_gate import MIN_SALE_NAIRA, paid_this_month, platform_fee_kobo
    from app.utils.invoice_delivery import online_invoice_fee

    amount = Decimal(amount)
    paid_count = paid_this_month(db, owner_id)
    owner = db.get(User, owner_id)
    # Below the minimum sale the invoice is manual and pays the minimum wallet fee.
    online = bool(owner and owner.online_payments_active) and amount >= MIN_SALE_NAIRA
    kobo = (
        online_invoice_fee(int(amount * 100), paid_count=paid_count) if online
        else platform_fee_kobo(amount, "manual", paid_count=paid_count)
    )
    return {
        "kobo": kobo, "naira": str(Decimal(kobo) / 100), "paid_from": "online_payment" if online else "wallet",
        "note": FEE_NOTE,
    }


def _template(phone: str | None, store: str, text: str, url: str) -> bool:
    name = settings.WHATSAPP_TEMPLATE_REPEAT_ORDER
    if not (name and phone and settings.WHATSAPP_API_KEY):
        return False
    try:
        from app.core.whatsapp import get_whatsapp_client
        from app.utils.whatsapp_budget import can_send_whatsapp, record_whatsapp_send

        if not can_send_whatsapp(priority=True):
            return False
        params = [store[:60], text[:300], url]
        components = [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}]
        ok = bool(get_whatsapp_client().send_template(
            phone, name, settings.WHATSAPP_TEMPLATE_LANGUAGE or "en", components,
        ))
        if ok:
            record_whatsapp_send(priority=True)
        return ok
    except Exception:  # noqa: BLE001 - fall back to email
        logger.exception("Repeat order template send failed")
        return False


def notify_customer(repeat: RepeatOrder, store: str, message: str, short: str) -> bool:
    """Open WhatsApp window → approved template (``short`` only) → email."""
    if repeat.customer_phone and orders.whatsapp_if_open(repeat.customer_phone, message):
        return True
    if _template(repeat.customer_phone, store, short, repeat_url(repeat.token)):
        return True
    if not repeat.customer_email:
        return False
    from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

    try:
        return bool(send_smtp_email(repeat.customer_email, f"Your repeat order with {store}", None, message))
    except EmailOutcomeUnknown:
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Repeat order email failed")
        return False


def _notify_seller(owner: User | None, subject: str, message: str) -> None:
    if owner is not None:
        orders.notify_seller(owner.email, owner.phone if owner.phone_verified else None, subject, message)


def _dashboard() -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/repeats"


def _pause(db, repeat_id: int, owner: User | None, customer: str, reason: str) -> str:
    """Pause a repeat whose cycle couldn't be invoiced. Nothing was created for this cycle."""
    repeat = db.get(RepeatOrder, repeat_id)
    if repeat is not None and repeat.status == "active":
        repeat.status = "paused"
    db.commit()
    _notify_seller(owner, "Repeat order paused", (
        f"We paused {customer}'s repeat order: {reason}\nNo order or invoice was created for this cycle. "
        f"Fix it, then resume the repeat here: {_dashboard()}"
    ))
    return "paused"


def _cycle_invoice_data(repeat: RepeatOrder, lines: list[dict], total: Decimal, due: dt.date, skipped) -> dict:
    from app.utils.feature_gate import MIN_SALE_NAIRA

    note = f"Repeat order ({INTERVAL_LABELS[repeat.interval]}) for {due:%a %d %b %Y}."
    if skipped:
        note += f" Left out: {', '.join(skipped)}."
    return {
        "customer_name": repeat.customer_name, "customer_phone": repeat.customer_phone,
        "customer_email": repeat.customer_email, "amount": total, "currency": "NGN",
        "lines": [
            {"description": line["description"], "quantity": line["quantity"],
             "unit_price": line["unit_price"], "product_id": line.get("product_id")}
            for line in lines
        ],
        "notes": note[:500],
        # One invoice per repeat per run date, even if the task is retried.
        "source_message_key": f"repeat:{repeat.id}:{due.isoformat()}",
        "queue_whatsapp_delivery": bool(repeat.customer_phone),
        # Small repeats (under the ₦100 minimum sale) still pay the minimum manual fee.
        **({"below_minimum_sale": True} if total < MIN_SALE_NAIRA else {}),
    }


def send_invoice(db, invoice, customer_phone: str | None, customer_email: str | None) -> None:
    """Deliver a cycle's invoice like a manual invoice: queued WhatsApp, then email."""
    if customer_phone:
        try:
            from app.bot.message_delivery import flush_replies

            flush_replies(invoice_id=invoice.id)
        except Exception:  # noqa: BLE001 - the WhatsApp outbox retries on its own
            logger.exception("Repeat invoice %s WhatsApp flush failed", invoice.invoice_id)
    if customer_email:
        try:
            from app.services.notification_service import NotificationService

            asyncio.run(NotificationService().send_invoice_email(invoice, customer_email, invoice.pdf_url))
        except Exception:  # noqa: BLE001
            logger.exception("Repeat invoice %s email failed", invoice.invoice_id)


def run_one(db, repeat: RepeatOrder, today: dt.date) -> str:
    """Claim and run one due repeat: one order and one invoice for this cycle.

    Returns "created", "paused" (couldn't price or invoice it: nothing created) or
    "skipped" (another worker had it, or this run date already has its order).
    """
    from app.core.exceptions import InvoiceBalanceExhaustedError
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import check_invoice_limit

    repeat_id, due = repeat.id, repeat.next_run_on
    following = next_date(repeat.interval, due, repeat.anchor_day)
    while following <= today:  # catch up after downtime with one order, not several
        following = next_date(repeat.interval, following, repeat.anchor_day)
    claimed = db.execute(
        update(RepeatOrder)
        .where(RepeatOrder.id == repeat_id, RepeatOrder.status == "active", RepeatOrder.next_run_on == due)
        .values(next_run_on=following, last_run_on=today)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        db.rollback()
        return "skipped"
    db.refresh(repeat)
    owner = db.get(User, repeat.user_id)
    store = _store_name(owner)
    customer = repeat.customer_name
    lines, total, skipped = price_lines(db, repeat.user_id, repeat.items or [], store_only=repeat.source == "store",
                                        today=today)
    if not lines:
        db.rollback()
        return _pause(db, repeat_id, owner, customer, f"{', '.join(skipped) or 'nothing to order'}.")
    if owner is None or not owner.bank_name or not owner.account_number:
        db.rollback()
        return _pause(db, repeat_id, owner, customer, "add your bank details in Settings so invoices can go out.")
    entry = StorefrontRequest(
        user_id=repeat.user_id, customer_name=customer, customer_phone=repeat.customer_phone,
        customer_email=repeat.customer_email, delivery_address=repeat.delivery_address,
        fulfilment_method=repeat.fulfilment_method, status="invoiced", amount=total, order_total=total,
        lines=[{**line, "unit_price": str(line["unit_price"])} for line in lines],
        tracking_token=orders.new_token(), source="store", repeat_order_id=repeat_id, repeat_run_on=due,
        notes=(f"Repeat order ({INTERVAL_LABELS[repeat.interval]})"
               + (f". Left out: {', '.join(skipped)}" if skipped else ""))[:500],
    )
    try:
        with db.begin_nested():
            db.add(entry)
            db.flush()
    except IntegrityError:
        # This run date already has its order (e.g. a retried task): never create two.
        db.commit()
        return "skipped"
    entry_id = entry.id
    data = _cycle_invoice_data(repeat, lines, total, due, skipped)
    try:
        check_invoice_limit(db, repeat.user_id)
        # The normal fee-charging path: wallet fee now, or the online fee when the buyer pays.
        invoice = build_invoice_service(db, user_id=repeat.user_id).create_invoice(
            repeat.user_id, data, async_pdf=False,
        )
    except InvoiceBalanceExhaustedError:
        db.rollback()
        return _pause(db, repeat_id, owner, customer, (
            "your invoice wallet is too low for this cycle's invoice fee. Top up your wallet."
        ))
    except Exception as exc:  # noqa: BLE001 - e.g. plan limits or a validation error
        db.rollback()
        logger.warning("Repeat order %s not invoiced: %s", repeat_id, exc)
        detail = getattr(exc, "detail", None) or str(exc) or "the invoice couldn't be created."
        return _pause(db, repeat_id, owner, customer, str(detail)[:200])
    entry = db.get(StorefrontRequest, entry_id)
    entry.invoice_id = invoice.id
    invoice.storefront_delivery_address = repeat.delivery_address
    repeat = db.get(RepeatOrder, repeat_id)
    repeat.last_request_id = entry_id
    db.commit()
    db.refresh(invoice)
    send_invoice(db, invoice, repeat.customer_phone, repeat.customer_email)
    fee = Decimal(invoice.platform_fee_kobo or 0) / 100
    fee_line = (
        f"\nSuoOps fee ₦{fee:,.2f} was charged from your wallet; cancelling the invoice doesn't refund it."
        if fee else "\nThe SuoOps online fee is taken when the buyer pays."
    )
    _notify_seller(owner, "Repeat order invoiced", (
        f"{customer}'s repeat order #{entry_id} went out with invoice {invoice.invoice_id}: "
        f"{summary(lines)} for ₦{total:,.2f}."
        + (f"\nLeft out: {', '.join(skipped)}." if skipped else "")
        + fee_line
        + f"\nTrack it: {settings.FRONTEND_URL.rstrip('/')}/dashboard/storefront/orders"
    ))
    notify_customer(repeat, store, buyer_message(repeat, store, lines, total, invoice.invoice_id),
                    f"Your repeat order is ready: {summary(lines)}. Invoice {invoice.invoice_id}, ₦{total:,.2f}")
    return "created"


def run_due(db, now: dt.datetime | None = None, limit: int = 200) -> dict[str, int]:
    """Create today's repeat orders (Lagos). Safe to run hourly: each run date is claimed once."""
    now = (now or lagos_now()).astimezone(orders._lagos())
    stats = {"created": 0, "paused": 0, "skipped": 0, **reconcile_pending(db, now)}
    if now.hour < RUN_HOUR:
        return stats
    today = now.date()
    ids = [row.id for row in db.query(RepeatOrder.id).filter(
        RepeatOrder.status == "active", RepeatOrder.next_run_on <= today,
    ).order_by(RepeatOrder.next_run_on, RepeatOrder.id).limit(limit)]
    for repeat_id in ids:
        repeat = db.get(RepeatOrder, repeat_id)
        if repeat is None:
            continue
        try:
            stats[run_one(db, repeat, today)] += 1
        except Exception:  # noqa: BLE001 - one bad repeat must not block the rest
            db.rollback()
            logger.exception("Repeat order %s failed", repeat_id)
    return stats


# ── Activation of buyer-started repeats ───────────────────────────────────────


def _activate(repeat: RepeatOrder, today: dt.date | None = None) -> bool:
    if repeat.status != "pending":
        return False
    repeat.status = "active"
    # The first order already covers today; the first cycle is always after it.
    _roll_forward(repeat, today or lagos_now().date())
    return True


def _stop_pending(repeat: RepeatOrder, why: str) -> bool:
    if repeat.status == "stopped":
        return False
    repeat.status = "stopped"
    logger.info("Repeat order %s stopped: %s", repeat.id, why)
    return True


def _for_request(db, request: StorefrontRequest) -> RepeatOrder | None:
    if not request.repeat_order_id:
        return None
    repeat = db.get(RepeatOrder, request.repeat_order_id)
    if repeat is None or repeat.user_id != request.user_id or repeat.first_request_id != request.id:
        return None
    return repeat


def on_request_invoiced(db, request: StorefrontRequest) -> None:
    """The seller issued the invoice for a repeat's first request: the repeat can start.

    Called inside the invoice-creation transaction, so a failed invoice leaves it pending.
    """
    repeat = _for_request(db, request)
    if repeat is not None:
        _activate(repeat)


def on_request_closed(db, request: StorefrontRequest) -> None:
    """The seller declined (or let lapse) a repeat's first request: never start it."""
    repeat = _for_request(db, request)
    if repeat is not None and repeat.status == "pending":
        _stop_pending(repeat, f"first request {request.status}")


def _first_invoice_repeats(db, invoice: Invoice) -> list[RepeatOrder]:
    request_ids = [rid for (rid,) in db.query(StorefrontRequest.id).filter(
        StorefrontRequest.invoice_id == invoice.id, StorefrontRequest.user_id == invoice.issuer_id,
    )]
    match = RepeatOrder.first_invoice_id == invoice.id
    if request_ids:
        match = match | RepeatOrder.first_request_id.in_(request_ids)
    return db.query(RepeatOrder).filter(RepeatOrder.user_id == invoice.issuer_id, match).all()


def on_invoice_status(db, invoice: Invoice, status: str) -> None:
    """Paying a repeat's first invoice starts it; cancelling its first invoice stops it."""
    if status not in ("paid", "cancelled") or invoice.id is None:
        return
    for repeat in _first_invoice_repeats(db, invoice):
        if status == "paid":
            _activate(repeat)
        else:
            _stop_pending(repeat, "first invoice cancelled")


def reconcile_pending(db, now: dt.datetime | None = None, limit: int = 500) -> dict[str, int]:
    """Backstop for the hooks: start or stop pending repeats from their first order's state."""
    now = now or lagos_now()
    stats = {"activated": 0, "stopped": 0}
    escrow_ttl = dt.timedelta(hours=settings.ESCROW_PENDING_ORDER_TTL_HOURS)

    def older(value: dt.datetime | None, ttl: dt.timedelta) -> bool:
        if value is None:
            return True
        return (value if value.tzinfo else value.replace(tzinfo=dt.UTC)) <= now - ttl

    for repeat in db.query(RepeatOrder).filter(RepeatOrder.status == "pending").order_by(RepeatOrder.id).limit(limit):
        changed = None
        if repeat.first_invoice_id is not None:
            invoice = db.get(Invoice, repeat.first_invoice_id)
            if invoice is not None and invoice.status == "paid":
                changed = "activated" if _activate(repeat, now.date()) else None
            elif invoice is None or invoice.status == "cancelled" or older(invoice.created_at, escrow_ttl):
                changed = "stopped" if _stop_pending(repeat, "first checkout not paid") else None
        elif repeat.first_request_id is not None:
            request = db.get(StorefrontRequest, repeat.first_request_id)
            invoice = request.invoice if request is not None else None
            if request is not None and request.status == "invoiced" and invoice is not None \
                    and invoice.status != "cancelled":
                changed = "activated" if _activate(repeat, now.date()) else None
            elif request is None or request.status != "pending" or older(request.created_at, FIRST_REQUEST_TTL):
                changed = "stopped" if _stop_pending(repeat, "first request not invoiced") else None
        elif older(repeat.created_at, FIRST_REQUEST_TTL):
            changed = "stopped" if _stop_pending(repeat, "no first order") else None
        if changed:
            stats[changed] += 1
    if stats["activated"] or stats["stopped"]:
        db.commit()
    return stats


# ── Views ─────────────────────────────────────────────────────────────────────


def latest_request(db, repeat: RepeatOrder) -> StorefrontRequest | None:
    if not repeat.last_request_id:
        return None
    row = db.get(StorefrontRequest, repeat.last_request_id)
    if row is None or row.repeat_order_id != repeat.id or row.user_id != repeat.user_id:
        return None
    return row


def item_names(db, repeat: RepeatOrder) -> list[str]:
    ids = [item["product_id"] for item in repeat.items or []]
    names = dict(db.query(Product.id, Product.name).filter(Product.user_id == repeat.user_id, Product.id.in_(ids))) \
        if ids else {}
    return [f"{item['quantity']} × {names.get(item['product_id'], 'Item')}" for item in repeat.items or []]


def _request_out(row: StorefrontRequest | None) -> dict | None:
    if row is None:
        return None
    return {
        "id": row.id, "status": row.status, "amount": str(row.amount),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "run_on": row.repeat_run_on.isoformat() if row.repeat_run_on else None,
        "invoice_id": getattr(row.invoice, "invoice_id", None),
        "invoice_status": getattr(row.invoice, "status", None),
        "lines": [
            {"description": line["description"], "quantity": line["quantity"],
             **{k: line[k] for k in ("options", "answers") if line.get(k)}}
            for line in row.lines or []
        ],
        "tracking_url": orders.tracking_url(row.tracking_token),
    }


def seller_out(db, repeat: RepeatOrder) -> dict:
    return {
        "id": repeat.id, "customer_name": repeat.customer_name, "customer_phone": repeat.customer_phone,
        "customer_email": repeat.customer_email, "interval": repeat.interval,
        "interval_label": INTERVAL_LABELS.get(repeat.interval), "status": repeat.status, "source": repeat.source,
        "next_run_on": repeat.next_run_on.isoformat(), "last_run_on": _iso_date(repeat.last_run_on),
        "items": item_names(db, repeat), "fulfilment_method": repeat.fulfilment_method,
        "latest_request": _request_out(latest_request(db, repeat)),
        "created_at": repeat.created_at.isoformat() if repeat.created_at else None,
        "fee_note": FEE_NOTE,
        "status_note": PENDING_NOTE if repeat.status == "pending" else None,
    }


def estimate(db, repeat_or_owner_id, items: list[dict] | None = None, *, store_only: bool = False) -> dict | None:
    """Today's price and SuoOps fee for one cycle, for the seller's fee copy."""
    owner_id = repeat_or_owner_id if isinstance(repeat_or_owner_id, int) else repeat_or_owner_id.user_id
    if items is None:
        items = repeat_or_owner_id.items or []
        store_only = repeat_or_owner_id.source == "store"
    lines, total, _skipped = price_lines(db, owner_id, items, store_only=store_only)
    if not lines:
        return None
    return {"amount": str(total), "fee": fee_preview(db, owner_id, total)}


def public_out(db, repeat: RepeatOrder) -> dict:
    """Buyer view: their items, schedule and the latest order. No contact details or address."""
    owner = db.get(User, repeat.user_id)
    latest = latest_request(db, repeat)
    invoice = latest.invoice if latest is not None else None
    unpaid = invoice is not None and invoice.status in ("pending", "awaiting_confirmation")
    return {
        "store": {"name": _store_name(owner), "slug": owner.storefront_slug if owner else None},
        "interval": repeat.interval, "interval_label": INTERVAL_LABELS.get(repeat.interval),
        "status": repeat.status, "next_run_on": repeat.next_run_on.isoformat(),
        "items": item_names(db, repeat),
        "latest_request": _request_out(latest),
        "pay_url": pay_url(invoice.invoice_id) if unpaid else None,
        "status_note": (
            ("Starts once the store sends your first invoice." if repeat.first_request_id
             else "Starts once your first order is paid.") if repeat.status == "pending" else None
        ),
        "can_skip": repeat.status == "active",
        "can_stop": repeat.status != "stopped",
    }


def _iso_date(value: dt.date | None) -> str | None:
    return value.isoformat() if value else None


def brief_map(db, owner_id: int, rows: list[StorefrontRequest]) -> dict[int, dict]:
    ids = {row.repeat_order_id for row in rows if row.repeat_order_id}
    if not ids:
        return {}
    repeats = {r.id: r for r in db.query(RepeatOrder).filter(RepeatOrder.user_id == owner_id, RepeatOrder.id.in_(ids))}
    out = {}
    for row in rows:
        repeat = repeats.get(row.repeat_order_id)
        if repeat is not None:
            out[row.id] = {
                "id": repeat.id, "interval": repeat.interval, "interval_label": INTERVAL_LABELS.get(repeat.interval),
                "status": repeat.status, "next_run_on": repeat.next_run_on.isoformat(),
            }
    return out


def for_tracking(db, row: StorefrontRequest) -> dict | None:
    if not row.repeat_order_id:
        return None
    repeat = db.get(RepeatOrder, row.repeat_order_id)
    if repeat is None or repeat.user_id != row.user_id:
        return None
    return {
        "interval": repeat.interval, "interval_label": INTERVAL_LABELS.get(repeat.interval),
        "status": repeat.status, "next_run_on": repeat.next_run_on.isoformat(), "url": repeat_url(repeat.token),
    }


# ── Actions ───────────────────────────────────────────────────────────────────


def _roll_forward(repeat: RepeatOrder, today: dt.date) -> None:
    while repeat.next_run_on <= today:
        repeat.next_run_on = next_date(repeat.interval, repeat.next_run_on, repeat.anchor_day)


def seller_action(repeat: RepeatOrder, action: str, today: dt.date | None = None) -> None:
    today = today or lagos_now().date()
    if repeat.status == "stopped":
        raise RepeatError("This repeat has stopped. Set up a new one instead.")
    if repeat.status == "pending" and action != "stop":
        raise RepeatError(
            "This repeat starts when you send the first invoice."
            if repeat.first_request_id else "This repeat starts when the buyer pays the first order."
        )
    if action == "pause":
        repeat.status = "paused"
    elif action == "resume":
        repeat.status = "active"
        if repeat.next_run_on < today:
            _roll_forward(repeat, today - dt.timedelta(days=1))
    elif action == "stop":
        repeat.status = "stopped"
    else:
        raise RepeatError("Unknown action.")


def buyer_action(db, repeat: RepeatOrder, action: str, today: dt.date | None = None) -> str:
    """Skip the next order or stop, from the buyer's link. Returns a short message for the buyer.

    Invoices already sent stay as they are: the buyer just doesn't pay one they don't want,
    and the seller can cancel it (the SuoOps fee is never refunded).
    """
    today = today or lagos_now().date()
    owner = db.get(User, repeat.user_id)
    who = repeat.customer_name
    if action == "skip":
        if repeat.status != "active":
            raise RepeatError("There's nothing to skip.")
        repeat.next_run_on = next_date(repeat.interval, repeat.next_run_on, repeat.anchor_day)
        _roll_forward(repeat, today)
        db.commit()
        _notify_seller(owner, "Repeat order skipped", (
            f"{who} skipped their next repeat order. The next one is on {repeat.next_run_on:%a %d %b}."
        ))
        return f"Skipped. Your next order is on {repeat.next_run_on:%a %d %b}."
    if action == "stop":
        if repeat.status == "stopped":
            return "Repeats are already stopped."
        repeat.status = "stopped"
        db.commit()
        _notify_seller(owner, "Repeat order stopped", f"{who} stopped their repeat order. {_dashboard()}")
        return "Stopped. You won't get more repeat orders."
    raise RepeatError("Unknown action.")

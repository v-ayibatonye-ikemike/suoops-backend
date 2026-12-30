"""Cash on delivery, delivery codes, rider settlement and merchant statements.

Money rules (no double counting):

* Own sales: the rider's collection is recorded as a payment on the order's open
  invoice (at most its balance), so it reaches revenue the same way any other
  payment does. Anything collected above the balance is shown as a variance,
  never as revenue.
* Merchant deliveries (a dispatch business delivering for another business): the
  cash collected belongs to the merchant and is never revenue. It is listed on the
  merchant statement with the delivery fees; the net is what to remit. The fees are
  the dispatch business's sales: they are billed to the merchant on one SuoOps
  invoice per run ("Invoice merchant" or the weekly run), each fee at most once.

A delivery code is four digits sent to the receiver. Only an HMAC of it is
stored, so nobody (the seller included) can read it back; it can only be
re-sent as a new code. Five wrong tries lock it until the seller sends a new one.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import hmac
import io
import logging
import re
import secrets
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Customer, Invoice, StorefrontRequest, User, utcnow
from app.models.ops_models import DeliveryCash, DispatchMerchant, RiderHandover
from app.services import order_ops
from app.services import storefront_orders as orders
from app.services.ops_board import LAGOS, BoardError, claim_day, lagos_today

logger = logging.getLogger(__name__)

CODE_MAX_FAILURES = 5
METHODS = ("cash", "transfer")
MAX_BULK_ROWS = 200
CENT = Decimal("0.01")


class CodError(BoardError):
    pass


class NothingToInvoice(CodError):
    pass


def money(value: Decimal | int | str | None) -> Decimal:
    return Decimal(value or 0).quantize(CENT, rounding=ROUND_HALF_UP)


# ── Delivery code ─────────────────────────────────────────────────────────────


def new_code() -> str:
    return f"{secrets.randbelow(10_000):04d}"


def code_hash(request_id: int, code: str) -> str:
    message = f"delivery-code:{request_id}:{code}".encode()
    return hmac.new(settings.JWT_SECRET.encode(), message, hashlib.sha256).hexdigest()


def code_locked(cash: DeliveryCash | None) -> bool:
    return bool(cash and cash.code_hash and (cash.code_failures or 0) >= CODE_MAX_FAILURES)


def code_required(cash: DeliveryCash | None) -> bool:
    return bool(cash and cash.code_hash and cash.code_verified_at is None)


def check_code(cash: DeliveryCash, request_id: int, code: str | None) -> str:
    """ok | missing | wrong | locked. A wrong code counts toward the lock."""
    if code_locked(cash):
        return "locked"
    if not code:
        return "missing"
    candidate = re.sub(r"\D", "", code)
    if len(candidate) == 4 and hmac.compare_digest(code_hash(request_id, candidate), cash.code_hash or ""):
        cash.code_verified_at = utcnow()
        return "ok"
    cash.code_failures = (cash.code_failures or 0) + 1
    return "locked" if code_locked(cash) else "wrong"


def send_code(row: StorefrontRequest, owner: User | None, code: str) -> str | None:
    """Send the code to the receiver. Returns the channel used, or None when nothing could be sent."""
    store = order_ops.store_name(owner)
    text = (
        f"{store}: your delivery code is {code}. Give it to the rider only when your order is in your hands."
    )
    for phone in dict.fromkeys(p for p in orders.buyer_phones(row) if p):
        if orders.whatsapp_if_open(phone, text):
            return "whatsapp"
    if row.customer_email:
        from app.utils.smtp import EmailOutcomeUnknown, send_smtp_email

        try:
            if send_smtp_email(row.customer_email, f"Your delivery code from {store}", None, text):
                return "email"
        except EmailOutcomeUnknown:
            return "email"
        except Exception:  # noqa: BLE001
            logger.exception("Delivery code email failed")
    digits = order_ops.phone_digits(row.customer_phone)
    if digits and settings.WHATSAPP_API_KEY:
        from app.bot.whatsapp_client import WhatsAppClient

        try:
            if WhatsAppClient(settings.WHATSAPP_API_KEY).send_otp_template(digits, code) is not None:
                return "whatsapp_code"
        except Exception:  # noqa: BLE001
            logger.exception("Delivery code WhatsApp failed")
    return None


def issue_code(row: StorefrontRequest, cash: DeliveryCash, owner: User | None) -> str:
    code = new_code()
    channel = send_code(row, owner, code)
    if channel is None:
        raise CodError(409, "We couldn't send a code to the receiver. Add their WhatsApp number or email first.")
    cash.code_hash = code_hash(row.id, code)
    cash.code_failures = 0
    cash.code_sent_at = utcnow()
    cash.code_verified_at = None
    return channel


# ── Cash on delivery (owner side) ─────────────────────────────────────────────


def owned_delivery(db: Session, owner_id: int, request_id: int) -> StorefrontRequest:
    row = (
        db.query(StorefrontRequest).filter_by(id=request_id, user_id=owner_id).with_for_update().one_or_none()
    )
    if row is None or row.status not in ("pending", "invoiced"):
        raise CodError(404, "Delivery not found.")
    if row.fulfilment_method != "delivery":
        raise CodError(409, "Cash on delivery is for delivery orders.")
    return row


def cash_for(db: Session, row: StorefrontRequest) -> DeliveryCash | None:
    return db.query(DeliveryCash).filter_by(request_id=row.id).one_or_none()


def _live_invoice(db: Session, owner_id: int, key: str | None) -> Invoice | None:
    if not key:
        return None
    invoice = db.query(Invoice).filter(Invoice.issuer_id == owner_id, Invoice.source_message_key == key).one_or_none()
    return invoice if invoice is not None and invoice.status != "cancelled" else None


def fee_invoice(db: Session, cash: DeliveryCash | None) -> Invoice | None:
    """The merchant's live SuoOps invoice that bills this delivery's fee."""
    return _live_invoice(db, cash.user_id, cash.fee_invoice_key) if cash is not None else None


def receiver_invoice(db: Session, cash: DeliveryCash | None) -> Invoice | None:
    """The receiver's live SuoOps invoice for a merchant delivery's cash on delivery."""
    return _live_invoice(db, cash.user_id, cash.cod_invoice_key) if cash is not None else None


INVOICE_BEFORE_DISPATCH = "Invoice the merchant for this delivery before dispatch."
RECEIVER_INVOICE_FIRST = "Send the receiver their invoice for the cash on delivery before dispatch."


def dispatch_block(db: Session, row: StorefrontRequest) -> str | None:
    """Why a merchant job can't go out for delivery or be completed yet (None when it can).

    Every sale goes through a SuoOps invoice: the delivery fee must be on an issued merchant
    invoice, and cash on delivery must be on an issued invoice sent to the receiver.
    """
    if not orders.is_merchant_job(row):
        return None
    cash = cash_for(db, row)
    if fee_invoice(db, cash) is None:
        return INVOICE_BEFORE_DISPATCH
    if cash.cod_amount is not None and receiver_invoice(db, cash) is None:
        return RECEIVER_INVOICE_FIRST
    return None


def issue_receiver_invoice(
    db: Session, owner_id: int, row: StorefrontRequest, cash: DeliveryCash, amount: Decimal, *,
    actor_id: int | None = None,
) -> tuple[Invoice, bool]:
    """Invoice the receiver of a merchant delivery for its cash on delivery (normal fee path). Commits.

    Returns ``(invoice, created)``; an issued one is reused. The key is stamped on the job in the
    same transaction that creates the invoice, under the business's row lock.
    """
    owner = db.query(User).filter(User.id == owner_id).with_for_update().one()
    live = receiver_invoice(db, cash)
    if live is not None:
        return live, False
    if owner.online_payments_active:
        raise CodError(409, "Online payments are on, so the receiver pays through the invoice link; "
                            "cash on delivery isn't available.")
    merchant = db.get(DispatchMerchant, cash.merchant_id) if cash.merchant_id else None
    seller = db.get(Customer, merchant.customer_id) if merchant is not None else None
    key = f"merchant-cod:{secrets.token_hex(16)}"
    cash.cod_invoice_key = key
    description = f"Order from {seller.name}, delivery #{row.id}" if seller and seller.name else f"Delivery #{row.id}"
    invoice = create_sent_invoice(db, owner_id, {
        "amount": money(amount), "source_message_key": key, "below_minimum_sale": True,
        "lines": [{"description": description[:200], "quantity": 1, "unit_price": money(amount)}],
        "customer_name": row.customer_name or "Customer", "customer_phone": row.customer_phone,
        "customer_email": row.customer_email,
        "notes": "Pay on delivery: cash to the rider, or transfer to the account on this invoice.",
    }, actor_id=actor_id)
    return invoice, True


def issue_receiver_invoices(db: Session, owner_id: int, request_ids: list[int], background_tasks=None) -> dict:
    """Receiver invoices for newly added merchant jobs with cash on delivery (best effort per job)."""
    sent, errors = 0, []
    for request_id in request_ids:
        row = db.get(StorefrontRequest, request_id)
        cash = cash_for(db, row) if row is not None else None
        if cash is None or cash.cod_amount is None:
            continue
        try:
            invoice, created = issue_receiver_invoice(db, owner_id, row, cash, cash.cod_amount)
        except CodError as exc:
            db.rollback()
            errors.append({"request_id": request_id, "error": str(exc)})
            continue
        if created:
            _send_later(background_tasks, invoice.id, row.customer_email)
            sent += 1
    return {"receiver_invoices": sent, "receiver_invoice_errors": errors}


def _send_later(background_tasks, invoice_pk: int, email: str | None) -> None:
    if background_tasks is not None:
        background_tasks.add_task(deliver_invoice, invoice_pk, email)
    else:
        deliver_invoice(invoice_pk, email)


def set_cod(
    db: Session, owner_id: int, request_id: int, *, amount: Decimal | None, cod: bool, require_code: bool,
    background_tasks=None,
) -> dict:
    """Mark a delivery as cash on delivery (and/or protect it with a delivery code)."""
    from app.services.invoice_payments import transfer_payable

    row = owned_delivery(db, owner_id, request_id)
    if row.status != "invoiced":
        raise CodError(409, "Send the invoice first.")
    if row.fulfilment_status == "completed":
        raise CodError(409, "This delivery is already completed.")
    cash = cash_for(db, row)
    if cash is not None and cash.collected_at is not None:
        raise CodError(409, "The rider already confirmed the cash for this delivery.")
    owner = db.get(User, owner_id)
    sent_balance = None
    balance_fee = None
    if cod and not orders.is_merchant_job(row):
        if orders.payable(row, row.invoice) is None and orders.can_send_balance(row, row.invoice):
            # Deposit paid, balance not invoiced yet: invoice and send it now, so the receiver sees
            # what to pay at the door and the cash has an invoice to land on.
            balance = ensure_balance_invoice(db, row, owner_id)
            if background_tasks is not None:
                background_tasks.add_task(deliver_invoice, balance.id, row.customer_email)
            else:
                deliver_invoice(balance.id, row.customer_email)
            sent_balance = balance.invoice_id
            balance_fee = str(charged_fee(db, balance))
            row = owned_delivery(db, owner_id, request_id)
            cash = cash_for(db, row)
        due = orders.payable(row, row.invoice)
        if due is not None and due is row.invoice and row.deposit_amount is not None:
            # Handover needs the balance invoiced, which needs the deposit paid first.
            raise CodError(409, "Get the deposit paid first. Cash on delivery can then collect the balance.")
        if due is None:
            raise CodError(409, "This order has nothing left to pay." if orders.fully_paid(row, row.invoice)
                           else "Send the balance invoice first.")
        if not transfer_payable(due, owner):
            raise CodError(409, "This invoice is paid through online checkout, so cash on delivery isn't available.")
        owed = amount_owed(row)
        amount = money(amount if amount is not None else owed)
        if amount > owed:
            raise CodError(422, f"The open invoice is for ₦{owed:,.2f}. Collect at most that; "
                                "anything more needs its own invoice.")
    elif cod:
        if amount is None:
            raise CodError(422, "Enter the amount to collect.")
        amount = money(amount)
        live = receiver_invoice(db, cash)
        if live is not None and money(live.amount) != amount:
            raise CodError(409, f"The receiver already has invoice {live.invoice_id} for ₦{money(live.amount):,.2f}. "
                                "Cancel it on Invoices to change the amount.")
    if cod and amount <= 0:
        raise CodError(422, "Enter the amount to collect.")
    if cash is None:
        cash = DeliveryCash(request_id=row.id, user_id=owner_id, code_failures=0)
        db.add(cash)
    cash.cod_amount = amount if cod else None
    receiver_sent = None
    if cod and orders.is_merchant_job(row):
        # No cash on delivery without an invoice: the receiver gets one for the amount, sent like any other.
        invoice, created = issue_receiver_invoice(db, owner_id, row, cash, amount)
        if created:
            _send_later(background_tasks, invoice.id, row.customer_email)
            receiver_sent = invoice.invoice_id
        cash = cash_for(db, owned_delivery(db, owner_id, request_id))
    channel = None
    if require_code and not code_required(cash):
        channel = issue_code(row, cash, owner)
    elif not require_code:
        cash.code_hash = None
        cash.code_failures = 0
        cash.code_verified_at = None
    db.commit()
    return {**cash_out(cash), "code_sent_via": channel, "balance_invoice_sent": sent_balance,
            "balance_invoice_fee": balance_fee, "receiver_invoice_sent": receiver_sent,
            "receiver_invoice_fee": str(charged_fee(db, receiver_invoice(db, cash))) if receiver_sent else None}


def resend_code(db: Session, owner_id: int, request_id: int) -> dict:
    row = owned_delivery(db, owner_id, request_id)
    if row.fulfilment_status == "completed":
        raise CodError(409, "This delivery is already completed.")
    cash = cash_for(db, row)
    if cash is None or not cash.code_hash:
        raise CodError(409, "This delivery doesn't use a delivery code.")
    channel = issue_code(row, cash, db.get(User, owner_id))
    db.commit()
    return {**cash_out(cash), "code_sent_via": channel}


def clear_cod(db: Session, owner_id: int, request_id: int) -> None:
    row = owned_delivery(db, owner_id, request_id)
    cash = cash_for(db, row)
    if cash is None:
        return
    if cash.collected_at is not None:
        raise CodError(409, "The rider already confirmed the cash for this delivery.")
    live = receiver_invoice(db, cash) if cash.cod_amount is not None else None
    if live is not None:
        raise CodError(409, f"The receiver has invoice {live.invoice_id} for this cash. Cancel it on Invoices first.")
    if cash.merchant_id is not None or cash.delivery_fee is not None:
        cash.cod_amount = None
        cash.code_hash = None
        cash.code_failures = 0
    else:
        db.delete(cash)
    db.commit()


def cash_out(cash: DeliveryCash | None) -> dict:
    if cash is None:
        return {"cod_amount": None, "code_required": False, "code_locked": False, "collected": None,
                "delivery_fee": None, "variance": None}
    collected = None
    if cash.collected_at is not None:
        collected = {
            "amount": str(money(cash.collected_amount)), "method": cash.collected_method,
            "at": cash.collected_at.isoformat(), "rider_name": cash.collected_rider_name,
            "recorded_payment": str(money(cash.recorded_payment)) if cash.recorded_payment is not None else None,
        }
    variance = None
    if cash.collected_at is not None and cash.cod_amount is not None:
        variance = str(money(cash.collected_amount) - money(cash.cod_amount))
    return {
        "cod_amount": str(money(cash.cod_amount)) if cash.cod_amount is not None else None,
        "code_required": bool(cash.code_hash), "code_locked": code_locked(cash),
        "code_sent_at": cash.code_sent_at.isoformat() if cash.code_sent_at else None,
        "code_verified": cash.code_verified_at is not None,
        "collected": collected, "delivery_fee": str(money(cash.delivery_fee)) if cash.delivery_fee is not None
        else None, "variance": variance,
    }


def open_deliveries(db: Session, owner_id: int, now: dt.datetime | None = None) -> list[dict]:
    """Delivery jobs still to complete, plus today's completed ones, with their cash details."""
    now = now or utcnow()
    start_today = lagos_day_bounds(lagos_today(now))[0]
    req = StorefrontRequest
    rows = (
        db.query(req)
        .filter(
            req.user_id == owner_id, req.status == "invoiced", req.fulfilment_method == "delivery",
            or_(req.fulfilment_status.is_(None), req.fulfilment_status != "completed",
                req.fulfilment_updated_at >= start_today),
        )
        .order_by(req.needed_by.is_(None), req.needed_by, req.id.desc())
        .limit(300)
        .all()
    )
    rows = [row for row in rows if orders.is_merchant_job(row) or (
        row.invoice is not None and row.invoice.status != "cancelled")]
    cash = {c.request_id: c for c in db.query(DeliveryCash).filter(
        DeliveryCash.user_id == owner_id, DeliveryCash.request_id.in_([r.id for r in rows] or [0]))}
    merchants = _merchant_names(db, owner_id)
    out = []
    for row in rows:
        entry = cash.get(row.id)
        merchant_job = orders.is_merchant_job(row)
        due = receiver_invoice(db, entry) if merchant_job else orders.payable(row, row.invoice)
        if merchant_job and due is not None and due.status not in ("pending", "awaiting_confirmation"):
            due = None
        billed = fee_invoice(db, entry) if merchant_job else None
        # Marking it COD will create and send the balance invoice; show the seller that invoice's fee.
        balance_fee = None
        if (due is None and not orders.is_merchant_job(row) and row.fulfilment_status != "completed"
                and orders.can_send_balance(row, row.invoice)):
            balance_fee = str(invoice_fee(db, owner_id, money(row.order_total or 0) - money(row.deposit_amount or 0)))
        out.append({
            "id": row.id, "customer_name": row.customer_name, "customer_phone": row.customer_phone,
            "delivery_address": row.delivery_address, "needed_by": row.needed_by.isoformat() if row.needed_by else None,
            "stage": orders.stage(row, row.invoice), "rider_name": row.rider_name, "rider_phone": row.rider_phone,
            "rider_url": order_ops.rider_url(row.rider_token),
            "merchant": merchants.get(entry.merchant_id) if entry and entry.merchant_id else None,
            "balance_due": str(money(due.balance_due)) if due is not None else None,
            # The invoice the receiver pays; "awaiting_confirmation" after the rider confirmed the cash.
            "invoice_id": due.invoice_id if due is not None else None,
            "invoice_status": due.status if due is not None else None,
            "balance_invoice_fee": balance_fee,
            # Merchant jobs: the fee's merchant invoice, and what still blocks dispatch.
            "fee_invoice_id": billed.invoice_id if billed is not None else None,
            "dispatch_blocked": dispatch_block(db, row) if merchant_job and row.fulfilment_status != "completed"
            else None,
            "amount": str(money(row.order_total or row.amount)),
            "is_merchant_job": orders.is_merchant_job(row),
            **cash_out(entry),
        })
    return out


def _merchant_names(db: Session, owner_id: int) -> dict[int, dict]:
    rows = (
        db.query(DispatchMerchant.id, Customer.name)
        .join(Customer, Customer.id == DispatchMerchant.customer_id)
        .filter(DispatchMerchant.user_id == owner_id)
    )
    return {merchant_id: {"id": merchant_id, "name": name} for merchant_id, name in rows}


# ── Rider drop-off ────────────────────────────────────────────────────────────


def rider_deliver(
    db: Session, row: StorefrontRequest, *, code: str | None, collected: Decimal | None, method: str | None,
    background_tasks,
) -> dict:
    """The rider finishes a delivery: checks the code, confirms the cash, completes the order."""
    invoice = row.invoice
    if "completed" not in orders.next_statuses(row, invoice):
        raise CodError(409, "This delivery can't be completed now. Refresh the page.")
    blocked = dispatch_block(db, row)
    if blocked:
        raise CodError(409, f"{blocked} Ask the business.")
    cash = cash_for(db, row)
    if code_required(cash):
        result = check_code(cash, row.id, code)
        if result != "ok":
            db.commit()  # keep the failed try
            if result == "missing":
                raise CodError(422, "Enter the 4-digit delivery code from the customer.")
            if result == "locked":
                raise CodError(423, "Too many wrong codes. Ask the seller to send the customer a new code.")
            left = CODE_MAX_FAILURES - (cash.code_failures or 0)
            raise CodError(403, f"That code is wrong. {left} {'try' if left == 1 else 'tries'} left.")
    is_cod = cash is not None and cash.cod_amount is not None
    if is_cod:
        if collected is None or method not in METHODS:
            raise CodError(422, "Enter the amount you collected and how the customer paid.")
        collected = money(collected)
        if collected < 0 or collected > money(cash.cod_amount) * 10 + 1_000_000:
            raise CodError(422, "Check the amount you collected.")
        cash.collected_amount = collected
        cash.collected_method = method
        cash.collected_at = utcnow()
        cash.collected_rider_name = row.rider_name
        cash.collected_rider_phone = row.rider_phone
    elif not orders.fully_paid(row, invoice):
        raise CodError(409, "This order isn't paid yet — the seller must confirm payment first.")
    order_ops.advance(db, row, invoice, "completed", background_tasks, by_rider=True)
    db.commit()
    if is_cod and collected > 0:
        _record_collection(db, row, cash, collected)
    return {"stage": orders.stage(row, row.invoice), "sharing": False,
            "variance": str(collected - money(cash.cod_amount)) if is_cod else None}


def amount_owed(row: StorefrontRequest) -> Decimal:
    """What the buyer owes on the order's open invoice (the only amount a rider may collect)."""
    due = orders.payable(row, row.invoice)
    return money(due.balance_due) if due is not None else Decimal("0")


def invoice_fee(db: Session, owner_id: int, amount: Decimal | int | str | None) -> Decimal:
    """The SuoOps fee the normal invoice path will charge for an invoice of ``amount`` (no exemptions).

    Manual invoices take it from the wallet at creation; online invoices carry the online fee.
    ₦0/free work still pays the minimum fee.
    """
    from app.utils.feature_gate import MIN_PLATFORM_FEE_KOBO, paid_this_month, platform_fee_kobo
    from app.utils.invoice_delivery import online_invoice_fee

    value = money(amount)
    if value <= 0:
        return money(Decimal(MIN_PLATFORM_FEE_KOBO) / 100)
    owner = db.get(User, owner_id)
    paid_count = paid_this_month(db, owner_id)
    if owner is not None and owner.online_payments_active:
        kobo = online_invoice_fee(int(value * 100), paid_count=paid_count)
    else:
        kobo = platform_fee_kobo(value, channel="manual", paid_count=paid_count)
    return money(Decimal(max(kobo, MIN_PLATFORM_FEE_KOBO)) / 100)


def charged_fee(db: Session, invoice: Invoice) -> Decimal:
    """What SuoOps actually charged for this invoice (wallet debit, or the online fee)."""
    from sqlalchemy import func

    from app.models.integrity_models import WalletEntry

    if invoice.online_fee_kobo is not None:
        return money(Decimal(invoice.online_fee_kobo) / 100)
    kobo = db.query(func.coalesce(func.sum(WalletEntry.amount_kobo), 0)).filter(
        WalletEntry.user_id == invoice.issuer_id, WalletEntry.reference == invoice.invoice_id,
        WalletEntry.kind == "invoice_fee",
    ).scalar()
    return money(Decimal(-int(kobo or 0)) / 100)


def create_sent_invoice(db: Session, owner_id: int, data: dict, *, actor_id: int | None = None):
    """Create a sales invoice through the normal invoice service, ready to send to the buyer.

    Same rules as creating one from the dashboard: bank details on file (manual invoices show
    them), plan limits and the normal SuoOps fee (wallet fee, or the online fee) with no exemptions.
    The buyer must be reachable (phone or email): an invoice is never silent.
    Queue the send with ``deliver_invoice``. Commits.
    """
    from fastapi import HTTPException

    from app.core.exceptions import SuoOpsException
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import check_invoice_limit

    if not data.get("customer_phone") and not data.get("customer_email"):
        raise CodError(409, "Add a phone number or email so they receive the invoice.")
    owner = db.get(User, owner_id)
    if owner is None or not owner.bank_name or not owner.account_number:
        raise CodError(409, "Add your bank details in Settings first. Customers need to know where to pay.")
    data = {**data, "invoice_type": "revenue", "currency": "NGN",
            "queue_whatsapp_delivery": bool(data.get("customer_phone"))}
    try:
        check_invoice_limit(db, owner_id)
        return build_invoice_service(db, user_id=owner_id).create_invoice(
            # Sync PDF so the sent invoice carries it; it falls back to async and never fails the call.
            issuer_id=owner_id, data=data, async_pdf=False, created_by_user_id=actor_id or owner_id,
        )
    except (ValueError, SuoOpsException) as exc:
        db.rollback()
        detail = getattr(exc, "message", None) or str(exc) or "Couldn't create the invoice."
        raise CodError(409, f"Couldn't create the invoice: {detail}") from exc
    except HTTPException as exc:
        db.rollback()
        raise CodError(exc.status_code if exc.status_code < 500 else 409, str(exc.detail)) from exc


def deliver_invoice(invoice_pk: int, email: str | None) -> None:
    """Send a new invoice the usual way: email with the PDF, and the queued WhatsApp message."""
    import asyncio

    from app.bot.message_delivery import flush_replies
    from app.db.session import SessionLocal
    from app.services.notification_service import NotificationService

    if email:
        try:
            with SessionLocal() as db:
                invoice = db.get(Invoice, invoice_pk)
                if invoice is not None:
                    asyncio.run(NotificationService().send_invoice_notification(
                        invoice=invoice, customer_email=email, customer_phone=None, pdf_url=invoice.pdf_url,
                    ))
                    db.commit()
        except Exception:  # noqa: BLE001 - the invoice exists; the seller can resend it
            logger.exception("Couldn't email invoice %s", invoice_pk)
    try:
        flush_replies(invoice_id=invoice_pk)
    except Exception:  # noqa: BLE001
        logger.exception("Couldn't send invoice %s on WhatsApp", invoice_pk)


def ensure_balance_invoice(db: Session, row: StorefrontRequest, owner_id: int):
    """Issue a deposit order's balance invoice (same terms and fee as the dashboard) for sending.

    The receiver gets it like any invoice, so they can transfer at the door or pay the rider.
    """
    return create_sent_invoice(db, owner_id, {
        "storefront_request_id": row.id, "request_balance": True,
        "amount": money(row.order_total or 0) - money(row.deposit_amount or 0),
        "customer_name": row.customer_name or "Customer", "customer_phone": row.customer_phone,
        "customer_email": row.customer_email,
    })


def _record_collection(db: Session, row: StorefrontRequest, cash: DeliveryCash, collected: Decimal) -> None:
    """Put the rider's confirmation on the order's open invoice, like a buyer's "I've paid".

    When the rider collected the invoice's full balance the invoice moves to "awaiting
    confirmation"; the seller confirms it paid on the invoice, as for any transfer. Less than
    the balance leaves the invoice open (settlement shows the shortfall); the seller records
    what they received on the invoice. Nothing is booked outside an invoice.
    """
    from app.services.invoice_payments import transfer_payable
    from app.services.invoice_service import build_invoice_service

    owner = db.get(User, row.user_id)
    if orders.is_merchant_job(row):
        due = receiver_invoice(db, cash)
    else:
        due = orders.payable(row, row.invoice)
    if owner is None or due is None or due.status != "pending" or not transfer_payable(due, owner):
        return
    balance = money(due.balance_due)
    if balance <= 0 or money(collected) < balance:
        return
    cash_id = cash.id
    try:
        build_invoice_service(db, user_id=owner.id).confirm_transfer(due.invoice_id)
    except Exception:  # noqa: BLE001 - the delivery is complete; the seller can confirm on the invoice
        db.rollback()
        logger.exception("COD confirmation for order %s failed", row.id)
        return
    saved = db.get(DeliveryCash, cash_id)
    if saved is not None:
        saved.recorded_payment = balance
        db.commit()


# ── Settlement ────────────────────────────────────────────────────────────────


def lagos_day_bounds(day: dt.date) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.combine(day, dt.time(), LAGOS).astimezone(dt.UTC)
    return start, start + dt.timedelta(days=1)


def rider_key(name: str | None, phone: str | None) -> str:
    digits = order_ops.phone_digits(phone) if phone else None
    if digits:
        return digits
    clean = re.sub(r"\s+", " ", (name or "").strip().lower())
    return f"name:{clean}"[:110] if clean else "unknown"


@dataclass
class Job:
    request_id: int
    expected: Decimal
    collected: Decimal | None = None
    method: str | None = None
    customer: str | None = None
    merchant: str | None = None


@dataclass
class RiderDay:
    key: str
    name: str | None
    phone: str | None = None
    jobs: list[Job] = field(default_factory=list)
    handovers: list[RiderHandover] = field(default_factory=list)


def summarise(rider: RiderDay) -> dict:
    """Expected vs collected vs handed over for one rider on one day (pure)."""
    done = [job for job in rider.jobs if job.collected is not None]
    waiting = [job for job in rider.jobs if job.collected is None]
    expected = sum((job.expected for job in rider.jobs), Decimal("0"))
    expected_done = sum((job.expected for job in done), Decimal("0"))
    cash = sum((job.collected for job in done if job.method == "cash"), Decimal("0"))
    transfer = sum((job.collected for job in done if job.method == "transfer"), Decimal("0"))
    short = sum((max(job.expected - job.collected, Decimal("0")) for job in done), Decimal("0"))
    over = sum((max(job.collected - job.expected, Decimal("0")) for job in done), Decimal("0"))
    handed = sum((money(h.amount) for h in rider.handovers), Decimal("0"))
    to_hand_over = cash - handed
    flags = []
    if short > 0:
        flags.append("short")
    if over > 0:
        flags.append("over")
    if to_hand_over > 0:
        flags.append("cash_with_rider")
    if to_hand_over < 0:
        flags.append("handed_over_more")
    if waiting:
        flags.append("not_delivered")
    return {
        "rider_key": rider.key, "rider_name": rider.name, "rider_phone": rider.phone,
        "jobs": len(rider.jobs), "delivered": len(done), "waiting": len(waiting),
        "expected": str(money(expected)), "expected_delivered": str(money(expected_done)),
        "collected_cash": str(money(cash)), "collected_transfer": str(money(transfer)),
        "collected": str(money(cash + transfer)),
        "short": str(money(short)), "over": str(money(over)),
        "handed_over": str(money(handed)), "to_hand_over": str(money(to_hand_over)),
        "flags": flags, "settled": not flags,
        "items": [
            {"request_id": job.request_id, "customer_name": job.customer, "merchant": job.merchant,
             "expected": str(money(job.expected)),
             "collected": str(money(job.collected)) if job.collected is not None else None, "method": job.method}
            for job in rider.jobs
        ],
        "handovers": [
            {"id": h.id, "amount": str(money(h.amount)), "method": h.method, "note": h.note,
             "created_at": h.created_at.isoformat() if h.created_at else None}
            for h in rider.handovers
        ],
    }


def settlement(db: Session, owner_id: int, day: dt.date, now: dt.datetime | None = None) -> dict:
    now = now or utcnow()
    start, end = lagos_day_bounds(day)
    riders: dict[str, RiderDay] = {}
    merchants = _merchant_names(db, owner_id)

    def rider(name: str | None, phone: str | None) -> RiderDay:
        key = rider_key(name, phone)
        entry = riders.setdefault(key, RiderDay(key=key, name=name, phone=phone))
        entry.name = entry.name or name
        entry.phone = entry.phone or phone
        return entry

    collected = (
        db.query(DeliveryCash, StorefrontRequest)
        .join(StorefrontRequest, StorefrontRequest.id == DeliveryCash.request_id)
        .filter(DeliveryCash.user_id == owner_id, DeliveryCash.cod_amount.isnot(None),
                DeliveryCash.collected_at >= start, DeliveryCash.collected_at < end)
        .all()
    )
    for cash, row in collected:
        rider(cash.collected_rider_name, cash.collected_rider_phone).jobs.append(Job(
            row.id, money(cash.cod_amount), money(cash.collected_amount), cash.collected_method, row.customer_name,
            (merchants.get(cash.merchant_id) or {}).get("name"),
        ))
    if day == lagos_today(now):
        waiting = (
            db.query(DeliveryCash, StorefrontRequest)
            .join(StorefrontRequest, StorefrontRequest.id == DeliveryCash.request_id)
            .filter(DeliveryCash.user_id == owner_id, DeliveryCash.cod_amount.isnot(None),
                    DeliveryCash.collected_at.is_(None), StorefrontRequest.status == "invoiced",
                    or_(StorefrontRequest.fulfilment_status.is_(None),
                        StorefrontRequest.fulfilment_status != "completed"),
                    or_(StorefrontRequest.rider_name.isnot(None), StorefrontRequest.rider_phone.isnot(None)))
            .all()
        )
        for cash, row in waiting:
            rider(row.rider_name, row.rider_phone).jobs.append(Job(
                row.id, money(cash.cod_amount), customer=row.customer_name,
                merchant=(merchants.get(cash.merchant_id) or {}).get("name"),
            ))
    for handover in db.query(RiderHandover).filter_by(user_id=owner_id, day=day).order_by(RiderHandover.id):
        entry = riders.setdefault(handover.rider_key, RiderDay(key=handover.rider_key, name=handover.rider_name))
        entry.handovers.append(handover)
    rows = [summarise(entry) for entry in sorted(riders.values(), key=lambda r: (r.name or r.key).lower())]
    totals = {
        key: str(sum((Decimal(row[key]) for row in rows), Decimal("0")))
        for key in ("expected", "collected_cash", "collected_transfer", "short", "over", "handed_over",
                    "to_hand_over")
    }
    return {"date": day.isoformat(), "riders": rows, "totals": totals,
            "flagged": sum(1 for row in rows if not row["settled"])}


def record_handover(
    db: Session, owner_id: int, recorded_by: int, *, rider_key_value: str, rider_name: str | None, day: dt.date,
    amount: Decimal, method: str, note: str | None,
) -> RiderHandover:
    if method not in METHODS:
        raise CodError(422, "Choose cash or transfer.")
    amount = money(amount)
    if amount <= 0:
        raise CodError(422, "Enter the amount handed over.")
    handover = RiderHandover(
        user_id=owner_id, rider_key=rider_key_value[:110], rider_name=(rider_name or None),
        day=day, amount=amount, method=method, note=(note or "").strip()[:200] or None,
        recorded_by_user_id=recorded_by,
    )
    db.add(handover)
    db.commit()
    return handover


def delete_handover(db: Session, owner_id: int, handover_id: int) -> None:
    handover = db.query(RiderHandover).filter_by(id=handover_id, user_id=owner_id).one_or_none()
    if handover is None:
        raise CodError(404, "Hand-over not found.")
    db.delete(handover)
    db.commit()


def cod_summary_message(data: dict, store: str) -> str | None:
    if not data["riders"]:
        return None
    totals = data["totals"]
    lines = [
        f"End of day cash for {store}:",
        f"Expected ₦{Decimal(totals['expected']):,.0f} · Collected ₦"
        f"{Decimal(totals['collected_cash']) + Decimal(totals['collected_transfer']):,.0f} · "
        f"Handed over ₦{Decimal(totals['handed_over']):,.0f}",
    ]
    for row in data["riders"]:
        if row["settled"]:
            continue
        name = row["rider_name"] or "Rider"
        notes = []
        if Decimal(row["to_hand_over"]) > 0:
            notes.append(f"₦{Decimal(row['to_hand_over']):,.0f} cash still with rider")
        if Decimal(row["short"]) > 0:
            notes.append(f"₦{Decimal(row['short']):,.0f} short")
        if row["waiting"]:
            notes.append(f"{row['waiting']} not delivered")
        if notes:
            lines.append(f"• {name}: " + ", ".join(notes))
    lines.append(f"{settings.FRONTEND_URL.rstrip('/')}/dashboard/deliveries/settlement")
    return "\n".join(lines)


def send_cod_summary(db: Session, owner_id: int, now: dt.datetime | None = None) -> bool:
    now = now or utcnow()
    owner = db.get(User, owner_id)
    if owner is None:
        return False
    today = lagos_today(now)
    message = cod_summary_message(settlement(db, owner_id, today, now), order_ops.store_name(owner))
    if message is None or not claim_day(db, owner_id, "cod_summary_sent_on", today):
        return False
    return orders.notify_seller(owner.email, owner.phone if owner.phone_verified else None,
                                "End of day cash", message)


def send_all_cod_summaries(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    start, end = lagos_day_bounds(lagos_today(now))
    owners = {uid for (uid,) in db.query(DeliveryCash.user_id).filter(
        DeliveryCash.cod_amount.isnot(None),
        or_(DeliveryCash.collected_at.is_(None), DeliveryCash.collected_at >= start),
        DeliveryCash.created_at >= now - dt.timedelta(days=14),
    ).distinct()}
    stats = {"businesses": len(owners), "sent": 0}
    for owner_id in sorted(owners):
        try:
            stats["sent"] += send_cod_summary(db, owner_id, now)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("COD summary failed for %s", owner_id)
    return stats


# ── Merchants (dispatch businesses) ───────────────────────────────────────────


def merchant_out(merchant: DispatchMerchant, customer: Customer) -> dict:
    return {
        "id": merchant.id, "customer_id": customer.id, "name": customer.name, "phone": customer.phone,
        "email": customer.email, "pickup_address": merchant.pickup_address,
        "default_fee": str(money(merchant.default_fee)) if merchant.default_fee is not None else None,
        "auto_invoice": bool(merchant.auto_invoice),
    }


def list_merchants(db: Session, owner_id: int) -> list[dict]:
    rows = (
        db.query(DispatchMerchant, Customer)
        .join(Customer, Customer.id == DispatchMerchant.customer_id)
        .filter(DispatchMerchant.user_id == owner_id)
        .order_by(Customer.name)
        .all()
    )
    return [merchant_out(m, c) for m, c in rows]


def create_merchant(
    db: Session, owner_id: int, *, name: str, phone: str | None, email: str | None, pickup_address: str | None,
    default_fee: Decimal | None, auto_invoice: bool = False,
) -> dict:
    customer = Customer(name=name.strip()[:120], phone=phone, email=email, extra={"dispatch_merchant": True})
    db.add(customer)
    db.flush()
    merchant = DispatchMerchant(
        user_id=owner_id, customer_id=customer.id, pickup_address=pickup_address,
        default_fee=money(default_fee) if default_fee is not None else None, auto_invoice=auto_invoice,
    )
    db.add(merchant)
    db.commit()
    return merchant_out(merchant, customer)


def owned_merchant(db: Session, owner_id: int, merchant_id: int) -> tuple[DispatchMerchant, Customer]:
    row = (
        db.query(DispatchMerchant, Customer)
        .join(Customer, Customer.id == DispatchMerchant.customer_id)
        .filter(DispatchMerchant.id == merchant_id, DispatchMerchant.user_id == owner_id)
        .one_or_none()
    )
    if row is None:
        raise CodError(404, "Merchant not found.")
    return row


def update_merchant(db: Session, owner_id: int, merchant_id: int, **changes) -> dict:
    merchant, customer = owned_merchant(db, owner_id, merchant_id)
    if changes.get("name"):
        customer.name = changes["name"].strip()[:120]
    for key in ("phone", "email"):
        if key in changes:
            setattr(customer, key, changes[key] or None)
    if "pickup_address" in changes:
        merchant.pickup_address = changes["pickup_address"] or None
    if "default_fee" in changes:
        fee = changes["default_fee"]
        merchant.default_fee = money(fee) if fee is not None else None
    if changes.get("auto_invoice") is not None:
        merchant.auto_invoice = bool(changes["auto_invoice"])
    db.commit()
    return merchant_out(merchant, customer)


def statement(db: Session, owner_id: int, merchant_id: int, start: dt.date, end: dt.date) -> dict:
    """Deliveries for a merchant between two Lagos dates (inclusive), with what to remit."""
    merchant, customer = owned_merchant(db, owner_id, merchant_id)
    lo, _ = lagos_day_bounds(start)
    _, hi = lagos_day_bounds(end)
    rows = (
        db.query(DeliveryCash, StorefrontRequest, Invoice)
        .join(StorefrontRequest, StorefrontRequest.id == DeliveryCash.request_id)
        .outerjoin(Invoice, _fee_invoice_join())
        .filter(DeliveryCash.user_id == owner_id, DeliveryCash.merchant_id == merchant.id,
                StorefrontRequest.created_at >= lo, StorefrontRequest.created_at < hi)
        .order_by(StorefrontRequest.created_at, StorefrontRequest.id)
        .all()
    )
    items = []
    cod_collected = fees = cod_expected = unbilled = Decimal("0")
    delivered = unbilled_count = 0
    for cash, row, fee_invoice in rows:
        done = row.fulfilment_status == "completed"
        fee = money(cash.delivery_fee) if done else Decimal("0")
        got = money(cash.collected_amount) if cash.collected_at is not None else Decimal("0")
        delivered += done
        fees += fee
        cod_collected += got
        cod_expected += money(cash.cod_amount) if cash.cod_amount is not None else Decimal("0")
        items.append({
            "request_id": row.id,
            "date": row.created_at.astimezone(LAGOS).date().isoformat() if row.created_at.tzinfo
            else row.created_at.date().isoformat(),
            "receiver": row.customer_name, "receiver_phone": row.customer_phone, "address": row.delivery_address,
            "status": orders.label(orders.stage(row, None), "delivery") if row.status == "invoiced" else row.status,
            "delivered": done, "rider_name": cash.collected_rider_name or row.rider_name,
            "cod_amount": str(money(cash.cod_amount)) if cash.cod_amount is not None else None,
            "collected": str(got) if cash.collected_at is not None else None,
            "method": cash.collected_method, "fee": str(money(cash.delivery_fee)),
            "fee_charged": str(fee),
            "fee_invoice_id": fee_invoice.invoice_id if fee_invoice is not None and fee_invoice.status != "cancelled"
            else None,
        })
        if items[-1]["fee_invoice_id"] is None and row.fulfilment_status != "cancelled":
            unbilled += money(cash.delivery_fee or 0)
            unbilled_count += 1
    return {
        "merchant": merchant_out(merchant, customer), "start": start.isoformat(), "end": end.isoformat(),
        "items": items,
        "totals": {
            "deliveries": len(items), "delivered": delivered, "cod_expected": str(money(cod_expected)),
            "cod_collected": str(money(cod_collected)), "fees": str(money(fees)),
            "net_to_remit": str(money(cod_collected - fees)),
            "fees_not_invoiced": str(money(unbilled)), "deliveries_not_invoiced": unbilled_count,
            # The SuoOps fee for invoicing those (normal invoice fee, no exemptions).
            "invoice_fee": str(invoice_fee(db, owner_id, unbilled)) if unbilled_count else None,
        },
    }


# ── Invoicing merchants for delivery fees ─────────────────────────────────────

MAX_FEE_LINES = 100


def _fee_invoice_join():
    return and_(Invoice.issuer_id == DeliveryCash.user_id, Invoice.source_message_key == DeliveryCash.fee_invoice_key)


def unbilled_fees(
    db: Session, owner_id: int, merchant_id: int, lo: dt.datetime | None = None, hi: dt.datetime | None = None,
):
    """Merchant jobs (delivered or not) that no live SuoOps invoice has billed yet, oldest first.

    Jobs can't be dispatched until billed, so the merchant is invoiced up front.

    Free (₦0) deliveries are included: every job goes on an invoice and pays the normal fee.
    """
    query = (
        db.query(DeliveryCash, StorefrontRequest)
        .join(StorefrontRequest, StorefrontRequest.id == DeliveryCash.request_id)
        .outerjoin(Invoice, _fee_invoice_join())
        .filter(
            DeliveryCash.user_id == owner_id, DeliveryCash.merchant_id == merchant_id,
            StorefrontRequest.status == "invoiced", StorefrontRequest.fulfilment_status.is_distinct_from("cancelled"),
            or_(DeliveryCash.fee_invoice_key.is_(None), Invoice.id.is_(None), Invoice.status == "cancelled"),
        )
    )
    if lo is not None:
        query = query.filter(StorefrontRequest.created_at >= lo)
    if hi is not None:
        query = query.filter(StorefrontRequest.created_at < hi)
    return query.order_by(StorefrontRequest.created_at, StorefrontRequest.id)


def _lagos_date(value: dt.datetime) -> dt.date:
    return (value if value.tzinfo else value.replace(tzinfo=dt.UTC)).astimezone(LAGOS).date()


def invoice_merchant(
    db: Session, owner_id: int, merchant_id: int, start: dt.date | None = None, end: dt.date | None = None,
    *, actor_id: int | None = None, background_tasks=None,
) -> dict:
    """Bill a merchant's unbilled delivery fees (any job, delivered or not; Lagos dates inclusive) on one invoice.

    Each job is stamped with the invoice's operation key in the same transaction that creates the
    invoice, under the business's row lock, so a fee is never billed twice (double taps, the weekly
    run and a manual run racing). A cancelled invoice frees its fees to be billed again.
    """
    merchant, customer = owned_merchant(db, owner_id, merchant_id)
    db.query(User).filter(User.id == owner_id).with_for_update().one()
    lo = lagos_day_bounds(start)[0] if start else None
    hi = lagos_day_bounds(end)[1] if end else None
    query = unbilled_fees(db, owner_id, merchant.id, lo, hi)
    total_jobs = query.count()
    rows = query.limit(MAX_FEE_LINES).all()
    if not rows:
        db.rollback()
        raise NothingToInvoice(409, "No jobs to invoice in this period.")
    key = f"merchant-fees:{secrets.token_hex(16)}"
    lines = []
    for cash, row in rows:
        cash.fee_invoice_key = key
        where = (row.delivery_address or "").strip()
        lines.append({
            "description": f"Delivery #{row.id} on {_lagos_date(row.created_at):%d %b}"
                           f"{' to ' + where if where else ''}"[:200],
            "quantity": 1, "unit_price": money(cash.delivery_fee or 0),
        })
    amount = money(sum((money(cash.delivery_fee or 0) for cash, _ in rows), Decimal("0")))
    days = sorted(_lagos_date(row.created_at) for _, row in rows)
    period = f"{days[0]:%d %b %Y}" if days[0] == days[-1] else f"{days[0]:%d %b} – {days[-1]:%d %b %Y}"
    data = {
        "amount": amount, "lines": lines, "source_message_key": key,
        # No exemptions: free or small totals are still invoiced and pay the minimum fee.
        "below_minimum_sale": True,
        "customer_name": customer.name or "Merchant", "customer_phone": customer.phone,
        "customer_email": customer.email,
        "notes": f"Delivery fees for {len(rows)} deliver{'y' if len(rows) == 1 else 'ies'}, {period}. "
                 "Thank you for your business.",
    }
    try:
        invoice = create_sent_invoice(db, owner_id, data, actor_id=actor_id)
    except CodError:
        db.rollback()
        raise
    if background_tasks is not None:
        background_tasks.add_task(deliver_invoice, invoice.id, customer.email)
    else:
        deliver_invoice(invoice.id, customer.email)
    return {
        "invoice_id": invoice.invoice_id, "amount": str(money(invoice.amount)), "deliveries": len(rows),
        "remaining": max(total_jobs - len(rows), 0), "period": period,
        "pay_url": f"{settings.FRONTEND_URL.rstrip('/')}/pay/{invoice.invoice_id}",
        "suoops_fee": str(charged_fee(db, invoice)),
        "sent_to": [c for c in (customer.phone and "WhatsApp", customer.email and "email") if c],
    }


def last_week(today: dt.date) -> tuple[dt.date, dt.date]:
    """Monday–Sunday of the Lagos week before ``today``'s week."""
    monday = today - dt.timedelta(days=today.weekday())
    return monday - dt.timedelta(days=7), monday - dt.timedelta(days=1)


def run_weekly_merchant_invoices(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Monday run: bill every auto-invoice merchant's unbilled fees up to last Sunday, once per week."""
    from sqlalchemy import update

    _, through = last_week(lagos_today(now))
    stats = {"invoiced": 0, "nothing": 0, "failed": 0}
    candidates = [
        (merchant_id, owner_id) for merchant_id, owner_id in db.query(DispatchMerchant.id, DispatchMerchant.user_id)
        .filter(DispatchMerchant.auto_invoice.is_(True), or_(
            DispatchMerchant.auto_invoiced_through.is_(None), DispatchMerchant.auto_invoiced_through < through,
        ))
    ]
    db.rollback()
    for merchant_id, owner_id in candidates:
        claimed = db.execute(
            update(DispatchMerchant)
            .where(DispatchMerchant.id == merchant_id, or_(
                DispatchMerchant.auto_invoiced_through.is_(None), DispatchMerchant.auto_invoiced_through < through,
            ))
            .values(auto_invoiced_through=through)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
        if not claimed:
            continue
        try:
            result = invoice_merchant(db, owner_id, merchant_id, None, through)  # sends it too
        except NothingToInvoice:
            stats["nothing"] += 1
            continue
        except CodError as exc:
            stats["failed"] += 1
            logger.warning("Weekly merchant invoice failed for merchant %s: %s", merchant_id, exc)
            continue
        except Exception:
            db.rollback()
            stats["failed"] += 1
            logger.exception("Weekly merchant invoice crashed for merchant %s", merchant_id)
            continue
        stats["invoiced"] += 1
        logger.info("Weekly merchant invoice %s sent for merchant %s", result["invoice_id"], merchant_id)
    return stats


def statement_csv(data: dict) -> str:
    from app.services.records_export import safe_cell

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Date", "Order", "Receiver", "Receiver phone", "Address", "Status", "Rider",
                     "COD to collect", "COD collected", "Paid by", "Delivery fee", "Fee invoice"])
    for item in data["items"]:
        writer.writerow([safe_cell(v) for v in (
            item["date"], item["request_id"], item["receiver"], item["receiver_phone"], item["address"],
            item["status"], item["rider_name"], item["cod_amount"] or "", item["collected"] or "",
            item["method"] or "", item["fee_charged"], item["fee_invoice_id"] or "",
        )])
    totals = data["totals"]
    writer.writerow([])
    writer.writerow(["Deliveries", totals["deliveries"]])
    writer.writerow(["Delivered", totals["delivered"]])
    writer.writerow(["COD collected", totals["cod_collected"]])
    writer.writerow(["Delivery fees", totals["fees"]])
    writer.writerow(["Net to remit", totals["net_to_remit"]])
    writer.writerow(["Fees not invoiced yet", totals["fees_not_invoiced"]])
    return buffer.getvalue()


# ── Bulk deliveries ───────────────────────────────────────────────────────────


_HEADER_ALIASES = {
    "address": "address", "delivery address": "address", "drop off": "address", "dropoff": "address",
    "phone": "phone", "receiver phone": "phone", "customer phone": "phone", "number": "phone",
    "name": "name", "receiver": "name", "receiver name": "name", "customer": "name", "customer name": "name",
    "cod": "cod", "cod amount": "cod", "amount": "cod", "collect": "cod", "cash": "cod",
    "fee": "fee", "delivery fee": "fee", "notes": "notes", "note": "notes",
}


def _amount(text: str | None) -> Decimal | None:
    cleaned = re.sub(r"[₦,\s]|ngn|naira", "", (text or "").lower())
    if not cleaned:
        return Decimal("0")
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    return value if 0 <= value <= Decimal("100000000") else None


def _phone(text: str | None) -> str | None:
    if not text or not re.fullmatch(r"\+?[\d ()-]{7,24}", text.strip()):
        return None
    digits = order_ops.phone_digits(text.strip())
    return f"+{digits}" if digits and len(digits) >= 10 else None


def parse_bulk(text: str, default_fee: Decimal | None = None) -> tuple[list[dict], list[dict]]:
    """Parse pasted rows: ``address, receiver phone, COD amount, fee`` (tabs or commas).

    A header row may name the columns (address, phone, name, cod, fee, notes) in any order.
    Without one, columns are read from the right so the address may contain commas.
    """
    lines = [line for line in (text or "").splitlines() if line.strip()]
    rows: list[dict] = []
    errors: list[dict] = []
    if not lines:
        return rows, [{"line": 0, "error": "Paste at least one delivery."}]
    sep = "\t" if any("\t" in line for line in lines) else ","
    header = [cell.strip().lower() for cell in lines[0].split(sep)]
    columns = [_HEADER_ALIASES.get(cell) for cell in header]
    has_header = "address" in columns and "phone" in columns
    body = lines[1:] if has_header else lines
    if len(body) > MAX_BULK_ROWS:
        return rows, [{"line": 0, "error": f"Add up to {MAX_BULK_ROWS} deliveries at a time."}]
    for number, line in enumerate(body, start=2 if has_header else 1):
        cells = [cell.strip() for cell in line.split(sep)]
        if has_header:
            values = {col: cells[i] if i < len(cells) else "" for i, col in enumerate(columns) if col}
            address, phone_text = values.get("address", ""), values.get("phone", "")
            cod_text, fee_text = values.get("cod", ""), values.get("fee")
            name, notes = values.get("name") or None, values.get("notes") or None
        else:
            name = notes = None
            fee_text = None
            # address…, phone, cod[, fee]
            if len(cells) >= 4 and _phone(cells[-3]):
                address, phone_text, cod_text, fee_text = ", ".join(cells[:-3]), cells[-3], cells[-2], cells[-1]
            elif len(cells) >= 3 and _phone(cells[-2]):
                address, phone_text, cod_text = ", ".join(cells[:-2]), cells[-2], cells[-1]
            else:
                errors.append({"line": number, "error": "Use: address, receiver phone, COD amount, fee."})
                continue
        address = re.sub(r"\s+", " ", address.replace("\t", ", ")).strip(" ,")
        phone = _phone(phone_text)
        cod = _amount(cod_text)
        fee = _amount(fee_text) if fee_text not in (None, "") else default_fee
        if len(address) < 4:
            errors.append({"line": number, "error": "Add the delivery address."})
        elif len(address) > 200:
            errors.append({"line": number, "error": "The address is too long (200 characters at most)."})
        elif phone is None:
            errors.append({"line": number, "error": "Check the receiver's phone number."})
        elif cod is None:
            errors.append({"line": number, "error": "Check the COD amount."})
        elif fee_text not in (None, "") and fee is None:
            errors.append({"line": number, "error": "Check the delivery fee."})
        else:
            rows.append({
                "line": number, "address": address, "phone": phone, "name": (name or "")[:100] or None,
                "cod_amount": str(money(cod)) if cod else None,
                "fee": str(money(fee)) if fee is not None else None, "notes": (notes or "")[:500] or None,
            })
    return rows, errors


def create_merchant_deliveries(
    db: Session, owner_id: int, merchant_id: int, rows: list[dict], *, needed_by: dt.datetime | None = None,
) -> list[int]:
    merchant, customer = owned_merchant(db, owner_id, merchant_id)
    ids = []
    for item in rows:
        fee = money(item.get("fee")) if item.get("fee") is not None else Decimal("0")
        cod = money(item.get("cod_amount")) if item.get("cod_amount") else None
        request = StorefrontRequest(
            user_id=owner_id, source="merchant", status="invoiced", customer_name=item.get("name") or "Receiver",
            customer_phone=item["phone"], fulfilment_method="delivery", delivery_address=item["address"],
            pickup_address=merchant.pickup_address, amount=fee, needed_by=needed_by,
            lines=[{"description": f"Delivery for {customer.name}"[:200], "quantity": 1, "unit_price": str(fee),
                    "product_id": None}],
            notes=item.get("notes"), tracking_token=orders.new_token(),
        )
        db.add(request)
        db.flush()
        db.add(DeliveryCash(
            request_id=request.id, user_id=owner_id, merchant_id=merchant.id, cod_amount=cod, delivery_fee=fee,
            code_failures=0,
        ))
        ids.append(request.id)
    db.commit()
    return ids


"""Cash on delivery, delivery codes, rider settlement and merchant statements.

Money rules (no double counting):

* Own sales: the rider's collection is recorded as a payment on the order's open
  invoice (at most its balance), so it reaches revenue the same way any other
  payment does. Anything collected above the balance is shown as a variance,
  never as revenue.
* Merchant deliveries (a dispatch business delivering for another business): the
  cash collected belongs to the merchant and is never revenue. It is listed on the
  merchant statement with the delivery fees; the net is what to remit.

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

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Customer, StorefrontRequest, User, utcnow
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


def set_cod(
    db: Session, owner_id: int, request_id: int, *, amount: Decimal | None, cod: bool, require_code: bool,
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
    if cod and not orders.is_merchant_job(row):
        if orders.payable(row, row.invoice) is None and orders.can_send_balance(row, row.invoice):
            # Deposit paid, balance not invoiced yet: invoice it now so the cash has an invoice to land on.
            ensure_balance_invoice(db, row, owner_id)
            row = owned_delivery(db, owner_id, request_id)
            cash = cash_for(db, row)
        due = orders.payable(row, row.invoice)
        if due is None:
            raise CodError(409, "This order has nothing left to pay." if orders.fully_paid(row, row.invoice)
                           else "Send the balance invoice first.")
        if not transfer_payable(due, owner):
            raise CodError(409, "This invoice is paid through online checkout, so cash on delivery isn't available.")
        amount = money(amount if amount is not None else amount_owed(row))
    elif cod:
        if amount is None:
            raise CodError(422, "Enter the amount to collect.")
        amount = money(amount)
    if cod and amount <= 0:
        raise CodError(422, "Enter the amount to collect.")
    if cash is None:
        cash = DeliveryCash(request_id=row.id, user_id=owner_id, code_failures=0)
        db.add(cash)
    cash.cod_amount = amount if cod else None
    channel = None
    if require_code and not code_required(cash):
        channel = issue_code(row, cash, owner)
    elif not require_code:
        cash.code_hash = None
        cash.code_failures = 0
        cash.code_verified_at = None
    db.commit()
    return {**cash_out(cash), "code_sent_via": channel}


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
        due = None if orders.is_merchant_job(row) else orders.payable(row, row.invoice)
        out.append({
            "id": row.id, "customer_name": row.customer_name, "customer_phone": row.customer_phone,
            "delivery_address": row.delivery_address, "needed_by": row.needed_by.isoformat() if row.needed_by else None,
            "stage": orders.stage(row, row.invoice), "rider_name": row.rider_name, "rider_phone": row.rider_phone,
            "rider_url": order_ops.rider_url(row.rider_token),
            "merchant": merchants.get(entry.merchant_id) if entry and entry.merchant_id else None,
            "balance_due": str(money(due.balance_due)) if due is not None else None,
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
    if is_cod and collected > 0 and not orders.is_merchant_job(row):
        _record_collection(db, row, cash, collected, method)
    return {"stage": orders.stage(row, row.invoice), "sharing": False,
            "variance": str(collected - money(cash.cod_amount)) if is_cod else None}


def amount_owed(row: StorefrontRequest) -> Decimal:
    """Everything the buyer still owes: the open invoice, plus a balance not invoiced yet."""
    due = orders.payable(row, row.invoice)
    owed = money(due.balance_due) if due is not None else Decimal("0")
    if row.deposit_amount is not None and orders.balance_invoice(row) is None and row.order_total is not None:
        owed += money(row.order_total) - money(row.deposit_amount)
    return owed


def ensure_balance_invoice(db: Session, row: StorefrontRequest, owner_id: int) -> None:
    """Issue a deposit order's balance invoice through the normal invoice path (same terms and fee).

    The buyer isn't sent it: the rider collects the balance at the door. Commits.
    """
    from fastapi import HTTPException

    from app.core.exceptions import SuoOpsException
    from app.services.invoice_service import build_invoice_service
    from app.utils.feature_gate import check_invoice_limit

    data = {
        "invoice_type": "revenue", "currency": "NGN", "storefront_request_id": row.id, "request_balance": True,
        "amount": money(row.order_total or 0) - money(row.deposit_amount or 0),
        "customer_name": row.customer_name or "Customer", "customer_phone": row.customer_phone,
        "customer_email": row.customer_email, "queue_whatsapp_delivery": False,
    }
    try:
        check_invoice_limit(db, owner_id)
        build_invoice_service(db, user_id=owner_id).create_invoice(
            # Sync PDF: it falls back to async and never fails the call if rendering or the queue is down.
            issuer_id=owner_id, data=data, async_pdf=False, created_by_user_id=owner_id,
        )
    except (ValueError, SuoOpsException) as exc:
        db.rollback()
        detail = getattr(exc, "message", None) or str(exc) or "Couldn't create the balance invoice."
        raise CodError(409, f"Couldn't create the balance invoice: {detail}") from exc
    except HTTPException as exc:
        db.rollback()
        raise CodError(exc.status_code if exc.status_code < 500 else 409, str(exc.detail)) from exc


def _record_collection(db: Session, row: StorefrontRequest, cash: DeliveryCash, collected: Decimal,
                       method: str) -> None:
    """Book the collection as payments on the order's invoices, each up to its balance, at most once.

    A deposit order whose balance isn't invoiced yet gets its balance invoice first, so cash over the
    deposit lands on it instead of being lost (or counted twice).
    """
    from app.services.invoice_payments import record_payment, transfer_payable
    from app.services.invoice_service import build_invoice_service

    owner = db.get(User, row.user_id)
    if owner is None:
        return
    request_id, cash_id, owner_id = row.id, cash.id, owner.id
    rider = row.rider_name or "the rider"
    note = f"Cash on delivery collected by {rider}" if method == "cash" else f"Paid by transfer at drop-off ({rider})"
    remaining, recorded, paid_ids = money(collected), Decimal("0"), set()
    for _ in range(2):  # deposit invoice, then balance invoice
        if remaining <= 0:
            break
        row = db.get(StorefrontRequest, request_id)
        due = orders.payable(row, row.invoice)
        if due is None and orders.can_send_balance(row, row.invoice):
            try:
                ensure_balance_invoice(db, row, owner_id)
            except CodError:
                logger.warning("Balance invoice for COD order %s could not be created", request_id)
                break
            row = db.get(StorefrontRequest, request_id)
            due = orders.payable(row, row.invoice)
        if due is None or due.id in paid_ids or not transfer_payable(due, db.get(User, owner_id)):
            break
        amount = min(remaining, money(due.balance_due))
        if amount <= 0:
            break
        try:
            record_payment(
                db, build_invoice_service(db, user_id=owner_id), issuer_id=owner_id, invoice_id=due.invoice_id,
                amount=amount, recorded_by=owner_id, note=note,
            )
        except (ValueError, LookupError):
            logger.warning("COD payment for order %s was not recorded", request_id)
            break
        except Exception:  # noqa: BLE001 - the delivery is complete; the seller can record it by hand
            logger.exception("COD payment for order %s failed", request_id)
            break
        paid_ids.add(due.id)
        remaining -= amount
        recorded += amount
    if recorded > 0:
        saved = db.get(DeliveryCash, cash_id)
        if saved is not None:
            saved.recorded_payment = recorded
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
    default_fee: Decimal | None,
) -> dict:
    customer = Customer(name=name.strip()[:120], phone=phone, email=email, extra={"dispatch_merchant": True})
    db.add(customer)
    db.flush()
    merchant = DispatchMerchant(
        user_id=owner_id, customer_id=customer.id, pickup_address=pickup_address,
        default_fee=money(default_fee) if default_fee is not None else None,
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
    db.commit()
    return merchant_out(merchant, customer)


def statement(db: Session, owner_id: int, merchant_id: int, start: dt.date, end: dt.date) -> dict:
    """Deliveries for a merchant between two Lagos dates (inclusive), with what to remit."""
    merchant, customer = owned_merchant(db, owner_id, merchant_id)
    lo, _ = lagos_day_bounds(start)
    _, hi = lagos_day_bounds(end)
    rows = (
        db.query(DeliveryCash, StorefrontRequest)
        .join(StorefrontRequest, StorefrontRequest.id == DeliveryCash.request_id)
        .filter(DeliveryCash.user_id == owner_id, DeliveryCash.merchant_id == merchant.id,
                StorefrontRequest.created_at >= lo, StorefrontRequest.created_at < hi)
        .order_by(StorefrontRequest.created_at, StorefrontRequest.id)
        .all()
    )
    items = []
    cod_collected = fees = cod_expected = Decimal("0")
    delivered = 0
    for cash, row in rows:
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
        })
    return {
        "merchant": merchant_out(merchant, customer), "start": start.isoformat(), "end": end.isoformat(),
        "items": items,
        "totals": {
            "deliveries": len(items), "delivered": delivered, "cod_expected": str(money(cod_expected)),
            "cod_collected": str(money(cod_collected)), "fees": str(money(fees)),
            "net_to_remit": str(money(cod_collected - fees)),
        },
    }


def statement_csv(data: dict) -> str:
    from app.services.records_export import safe_cell

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Date", "Order", "Receiver", "Receiver phone", "Address", "Status", "Rider",
                     "COD to collect", "COD collected", "Paid by", "Delivery fee"])
    for item in data["items"]:
        writer.writerow([safe_cell(v) for v in (
            item["date"], item["request_id"], item["receiver"], item["receiver_phone"], item["address"],
            item["status"], item["rider_name"], item["cod_amount"] or "", item["collected"] or "",
            item["method"] or "", item["fee_charged"],
        )])
    totals = data["totals"]
    writer.writerow([])
    writer.writerow(["Deliveries", totals["deliveries"]])
    writer.writerow(["Delivered", totals["delivered"]])
    writer.writerow(["COD collected", totals["cod_collected"]])
    writer.writerow(["Delivery fees", totals["fees"]])
    writer.writerow(["Net to remit", totals["net_to_remit"]])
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


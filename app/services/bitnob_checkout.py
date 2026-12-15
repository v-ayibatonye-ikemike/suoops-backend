import re
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import BitnobLiveCheckout, BitnobLiveDeposit, Invoice, StorefrontOrderEscrow, User
from app.services.bitnob_live import (
    BitnobLiveError,
    create_ethereum_address,
    execute_conversion,
    fetch_usdt_quote,
    parse_confirmed_deposit,
    verify_conversion_credit,
)
from app.services.invoice_payment_service import PaymentInitError, reserve_bitnob_checkout
from app.services.flutterwave_subaccount_service import split_settlement_frozen
from app.services.merchant_payment_policy import merchant_uses_platform_balance, merchant_verified


def available(issuer: User) -> bool:
    return bool(
        settings.ENV == "prod" and settings.BITNOB_LIVE_CHECKOUT_ENABLED and settings.ESCROW_ENABLED
        and settings.BITNOB_LIVE_COMPANY_ID.strip() and settings.BITNOB_LIVE_CLIENT_ID.strip()
        and settings.BITNOB_LIVE_CLIENT_SECRET.get_secret_value().strip()
        and settings.BITNOB_LIVE_WEBHOOK_SECRET.get_secret_value()
        and issuer.online_payments_active and merchant_verified(issuer)
        and merchant_uses_platform_balance(issuer) and not split_settlement_frozen(issuer)
    )


def public_status(row: BitnobLiveCheckout) -> dict[str, str | int]:
    result: dict[str, str | int] = {
        "state": row.state, "reference": row.reference, "amount_kobo": row.amount_kobo,
    }
    if row.state == "awaiting_deposit" and row.address and row.estimated_units is not None:
        result.update(
            address=row.address, chain="ethereum", estimated_usdt_units=row.estimated_units,
        )
    return result


def _lock_invoice(db: Session, invoice_id: int) -> Invoice | None:
    return db.get(Invoice, invoice_id, populate_existing=True, with_for_update=True)


def _protected_total(db: Session, invoice: Invoice, reference: str, *, funded: bool = False) -> int:
    escrow = (
        db.query(StorefrontOrderEscrow).filter_by(invoice_id=invoice.id)
        .populate_existing().with_for_update().one_or_none()
    )
    if (
        invoice.bitnob_checkout_reference != reference or invoice.status != ("paid" if funded else "pending")
        or invoice.currency != "NGN" or escrow is None or escrow.seller_id != invoice.issuer_id
        or escrow.status not in ({"held", "disputed"} if funded else {"pending"})
        or (not funded and escrow.held_for_review)
        or escrow.charge_reference != (reference if funded else None)
        or escrow.transfer_reference or invoice.amount * 100 != escrow.gross_kobo
    ):
        raise PaymentInitError("Bitnob checkout requires payment review.", 409)
    return escrow.gross_kobo + escrow.fee_kobo + (escrow.delivery_fee_kobo or 0)


def prepare_checkout(db: Session, invoice: Invoice, issuer: User) -> BitnobLiveCheckout:
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", settings.BITNOB_LIVE_COMPANY_ID.strip())
        or not settings.BITNOB_LIVE_CLIENT_ID.strip()
        or not settings.BITNOB_LIVE_CLIENT_SECRET.get_secret_value().strip()
        or not settings.BITNOB_LIVE_WEBHOOK_SECRET.get_secret_value()
    ):
        raise PaymentInitError("Bitnob checkout is not configured.", 503)
    invoice_id = invoice.id
    reference = reserve_bitnob_checkout(db, invoice, issuer)
    locked = _lock_invoice(db, invoice_id)
    if locked is None:
        db.rollback()
        raise PaymentInitError("Invoice is unavailable.", 409)
    try:
        total = _protected_total(db, locked, reference)
        row = db.get(BitnobLiveCheckout, invoice_id, populate_existing=True)
        if row:
            if row.reference != reference or row.amount_kobo != total:
                raise PaymentInitError("Bitnob checkout details changed.", 409)
            db.commit()
            return row
        row = BitnobLiveCheckout(invoice_id=invoice_id, reference=reference, amount_kobo=total, state="preparing")
        db.add(row)
        db.commit()
    except PaymentInitError:
        db.rollback()
        raise

    try:
        quote = fetch_usdt_quote(settings, total)
        address = create_ethereum_address(settings, reference)
    except BitnobLiveError:
        row.state = "preparation_review"
        db.commit()
        raise

    locked = _lock_invoice(db, invoice_id)
    row.address = address
    row.estimated_units = quote.required_units
    try:
        if locked is None or _protected_total(db, locked, reference) != total:
            raise PaymentInitError("Bitnob checkout details changed.", 409)
    except PaymentInitError:
        row.state = "preparation_review"
        db.commit()
        raise
    row.state = "awaiting_deposit"
    db.commit()
    return row


def record_confirmed_deposit(db: Session, raw: bytes, signature: str) -> str:
    event = parse_confirmed_deposit(settings, raw, signature)
    if event is None:
        return "test"
    event_id, transaction_id = str(event.event_id), str(event.transaction_id)
    checkout = db.query(BitnobLiveCheckout).filter_by(address=event.address).one_or_none()
    if checkout is None or _lock_invoice(db, checkout.invoice_id) is None:
        db.rollback()
        raise PaymentInitError("Bitnob deposit has no matching checkout.", 409)
    db.refresh(checkout, with_for_update=True)
    prior = db.get(BitnobLiveDeposit, transaction_id)
    if prior:
        matches = (
            prior.invoice_id == checkout.invoice_id and prior.tx_hash == event.tx_hash and prior.units == event.units
        )
        state = checkout.state
        db.rollback()
        if not matches:
            raise PaymentInitError("Conflicting Bitnob deposit evidence.", 409)
        return state
    db.add(BitnobLiveDeposit(
        invoice_id=checkout.invoice_id, transaction_id=transaction_id,
        event_id=event_id, tx_hash=event.tx_hash, units=event.units,
    ))
    checkout.state = "deposit_received" if checkout.state == "awaiting_deposit" else "deposit_review"
    state = checkout.state
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise PaymentInitError("Conflicting Bitnob deposit identifiers.", 409) from exc
    return state


def assess_deposit(db: Session, invoice_id: int) -> str:
    invoice = _lock_invoice(db, invoice_id)
    checkout = db.get(BitnobLiveCheckout, invoice_id, populate_existing=True, with_for_update=True)
    if invoice is None or checkout is None or checkout.state != "deposit_received":
        db.rollback()
        raise PaymentInitError("No Bitnob deposit is ready for assessment.", 409)
    try:
        total = _protected_total(db, invoice, checkout.reference)
    except PaymentInitError:
        checkout.state = "deposit_review"
        db.commit()
        raise
    rows = db.query(BitnobLiveDeposit).filter_by(invoice_id=invoice_id).limit(2).all()
    if len(rows) != 1 or total != checkout.amount_kobo:
        checkout.state = "deposit_review"
    else:
        try:
            quote = fetch_usdt_quote(settings, total)
        except BitnobLiveError:
            db.rollback()
            raise
        checkout.state = (
            "conversion_review" if quote.covers_deposit(rows[0].units, datetime.now(timezone.utc))
            else "deposit_review"
        )
    state = checkout.state
    db.commit()
    return state


def convert_reviewed_deposit(db: Session, invoice_id: int, reviewer_id: int) -> str:
    invoice = _lock_invoice(db, invoice_id)
    checkout = db.get(BitnobLiveCheckout, invoice_id, populate_existing=True, with_for_update=True)
    if invoice is None or checkout is None or checkout.conversion or checkout.state not in {
        "deposit_received", "conversion_review",
    }:
        db.rollback()
        raise PaymentInitError("There is no unclaimed Bitnob conversion to review.", 409)
    try:
        total = _protected_total(db, invoice, checkout.reference)
        deposits = db.query(BitnobLiveDeposit).filter_by(invoice_id=invoice_id).limit(2).all()
        if total != checkout.amount_kobo or len(deposits) != 1:
            raise PaymentInitError("Reserved total or deposit count changed.", 409)
        quote = fetch_usdt_quote(settings, total)
        deposit = deposits[0]
        if not quote.covers_deposit(deposit.units, datetime.now(timezone.utc)):
            checkout.state = "deposit_review"
            db.commit()
            raise PaymentInitError("The deposit does not cover a fresh quote; review is required.", 409)
        reference = f"trade-{checkout.reference}"
        intent = {
            "reference": reference, "transaction_id": deposit.transaction_id, "quote_id": quote.id,
            "amount_kobo": total, "units": quote.required_units, "price": quote.price,
            "surplus_units": deposit.units - quote.required_units,
            "expires_at": quote.expires_at.isoformat(), "reviewer_id": reviewer_id,
        }
        checkout.conversion = intent
        checkout.state = "conversion_pending"
        db.commit()
    except (PaymentInitError, BitnobLiveError):
        db.rollback()
        raise

    order_id = execute_conversion(settings, reference, quote)
    _lock_invoice(db, invoice_id)
    db.refresh(checkout, with_for_update=True)
    checkout.conversion = {**intent, "order_id": order_id}
    db.commit()
    return reconcile_conversion(db, invoice_id)


def reconcile_conversion(db: Session, invoice_id: int) -> str:
    from app.services.bitnob_live import UsdtQuote

    invoice = _lock_invoice(db, invoice_id)
    checkout = db.get(BitnobLiveCheckout, invoice_id, populate_existing=True, with_for_update=True)
    if invoice is None or checkout is None or not checkout.conversion or not checkout.conversion.get("order_id"):
        db.rollback()
        raise PaymentInitError("Look up the original Bitnob conversion reference before retrying.", 409)
    intent = checkout.conversion
    try:
        quote = UsdtQuote(
            intent["quote_id"], intent["amount_kobo"], intent["units"],
            datetime.fromisoformat(intent["expires_at"]), intent["price"],
        )
        verify_conversion_credit(settings, intent["order_id"], quote)
    except BitnobLiveError:
        db.rollback()
        raise
    if checkout.state == "conversion_pending":
        from app.services.invoice_service import build_invoice_service

        if _protected_total(db, invoice, checkout.reference) != checkout.amount_kobo:
            db.rollback()
            raise PaymentInitError("Bitnob conversion no longer matches the reserved invoice.", 409)
        checkout.state = "ngn_settlement_review"
        db.flush()
        build_invoice_service(db).update_status(
            invoice.issuer_id, invoice.invoice_id, "paid", via_online=True, bitnob_credit_verified=True,
        )
    state = checkout.state
    db.commit()
    return state

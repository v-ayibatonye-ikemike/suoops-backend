import re
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import BitnobLiveCheckout, BitnobLiveDeposit, Invoice, StorefrontOrderEscrow, User
from app.services.bitnob_live import (
    BitnobLiveError,
    create_crypto_address,
    create_ethereum_address,
    estimate_deposit_units,
    execute_conversion,
    fetch_crypto_quote,
    fetch_deposit_rate,
    fetch_exact_input_quote,
    fetch_usdt_quote,
    parse_confirmed_deposit,
    verify_conversion_credit,
)
from app.services.flutterwave_subaccount_service import split_settlement_frozen
from app.services.invoice_payment_service import (
    PaymentInitError,
    check_usdt_collection,
    reserve_bitnob_checkout,
    usdt_invoice_units,
)
from app.services.merchant_payment_policy import merchant_uses_platform_balance, merchant_verified
from app.utils.invoice_assets import ASSETS, checkout_assets, reserved_asset


def _coin(reference: str) -> str:
    coin = reserved_asset(reference)
    if coin is None:
        raise PaymentInitError("Unknown crypto reservation. Review required.", 409)
    return coin


def _target_quote(reference: str, total: int):
    asset = _coin(reference)
    quote = fetch_usdt_quote(settings, total) if asset == "USDT" else fetch_crypto_quote(settings, total, asset)
    if quote.asset != asset or quote.amount_kobo != total or quote.exact_input:
        raise BitnobLiveError("Quote does not match the reserved coin and naira amount.")
    return quote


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
        asset = _coin(row.reference)
        result.update(address=row.address, chain=ASSETS[asset].chain)
        if asset == "USDT":
            result["estimated_usdt_units"] = row.estimated_units
        else:
            result.update(asset=asset, estimated_units=row.estimated_units)
    return result


def _lock_invoice(db: Session, invoice_id: int) -> Invoice | None:
    return db.get(Invoice, invoice_id, populate_existing=True, with_for_update=True)


def _protected_total(db: Session, invoice: Invoice, reference: str, *, funded: bool = False) -> int:
    escrow = (
        db.query(StorefrontOrderEscrow).filter_by(invoice_id=invoice.id)
        .populate_existing().with_for_update().one_or_none()
    )
    if invoice.currency == "USDT":
        units = usdt_invoice_units(invoice)
        row = db.get(BitnobLiveCheckout, invoice.id)
        if (
            _coin(reference) != "USDT" or invoice.bitnob_checkout_reference != reference
            or invoice.status != ("paid" if funded else "pending")
            or (row and (row.reference != reference or row.estimated_units != units))
        ):
            raise PaymentInitError("USDT reservation changed.", 409)
        if not funded and escrow is None:
            return 0
        if (
            funded and row and row.conversion and row.conversion.get("units") == units
            and escrow and escrow.seller_id == invoice.issuer_id and escrow.status in {"held", "disputed"}
            and escrow.charge_reference == reference and not escrow.transfer_reference
            and not escrow.delivery_fee_kobo and escrow.gross_kobo == row.amount_kobo == row.conversion["amount_kobo"]
            and escrow.fee_kobo == row.conversion["fee_kobo"]
            and escrow.payout_kobo == escrow.gross_kobo - escrow.fee_kobo
        ):
            return escrow.gross_kobo
        raise PaymentInitError("USDT escrow requires payment review.", 409)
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


def prepare_checkout(db: Session, invoice: Invoice, issuer: User, *, asset: str = "USDT") -> BitnobLiveCheckout:
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", settings.BITNOB_LIVE_COMPANY_ID.strip())
        or not settings.BITNOB_LIVE_CLIENT_ID.strip()
        or not settings.BITNOB_LIVE_CLIENT_SECRET.get_secret_value().strip()
        or not settings.BITNOB_LIVE_WEBHOOK_SECRET.get_secret_value()
    ):
        raise PaymentInitError("Bitnob checkout is not configured.", 503)
    invoice_id = invoice.id
    if asset not in checkout_assets() or (invoice.bitnob_checkout_reference
                                          and reserved_asset(invoice.bitnob_checkout_reference) != asset):
        raise PaymentInitError("This coin is not available for this checkout.", 409)
    existing = db.get(BitnobLiveCheckout, invoice_id)
    rate = None
    if invoice.currency == "NGN" and (not existing or existing.state == "awaiting_deposit"):
        rate = fetch_deposit_rate(settings, asset)
    reference = reserve_bitnob_checkout(db, invoice, issuer, asset=asset, deposit_rate=rate)
    locked = _lock_invoice(db, invoice_id)
    if locked is None:
        db.rollback()
        raise PaymentInitError("Invoice is unavailable.", 409)
    try:
        units = usdt_invoice_units(locked) if locked.currency == "USDT" else None
        total = _protected_total(db, locked, reference)
        row = db.get(BitnobLiveCheckout, invoice_id, populate_existing=True)
        if row:
            if units is not None and row.conversion:
                total = row.conversion["amount_kobo"]
            if row.reference != reference or row.amount_kobo != total:
                raise PaymentInitError("Bitnob checkout details changed.", 409)
            if locked.currency == "NGN" and row.state == "awaiting_deposit":
                if rate is None:
                    raise PaymentInitError("Refresh the payment estimate.", 409)
                row.estimated_units = estimate_deposit_units(total, asset, rate)
            db.commit()
            return row
        if units is None:
            if rate is None:
                raise PaymentInitError("Refresh the payment estimate.", 409)
            units = estimate_deposit_units(total, asset, rate)
        row = BitnobLiveCheckout(invoice_id=invoice_id, reference=reference, amount_kobo=total, state="preparing")
        row.estimated_units = units
        db.add(row)
        db.commit()
    except (PaymentInitError, BitnobLiveError):
        db.rollback()
        raise

    try:
        address = (create_ethereum_address(settings, reference) if asset == "USDT"
                   else create_crypto_address(settings, reference, asset))
    except BitnobLiveError:
        row.state = "preparation_review"
        db.commit()
        raise

    locked = _lock_invoice(db, invoice_id)
    row.address = address
    row.estimated_units = units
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
    if (reserved_asset(checkout.reference) != event.asset or event.asset not in ASSETS
            or event.chain != ASSETS[event.asset].chain or checkout.address != event.address):
        db.rollback()
        raise PaymentInitError("Deposit coin or network does not match this reservation.", 409)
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
    elif invoice.currency == "USDT":
        checkout.state = "conversion_review" if rows[0].units >= usdt_invoice_units(invoice) else "deposit_review"
    else:
        try:
            quote = _target_quote(checkout.reference, total)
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


def convert_reviewed_deposit(
    db: Session, invoice_id: int, reviewer_id: int, *,
    expected_units: int | None = None, minimum_kobo: int | None = None,
) -> str:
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
        deposit = deposits[0]
        if invoice.currency != "USDT" and (expected_units is not None or minimum_kobo is not None):
            raise PaymentInitError("Invoice currency changed.", 409)
        if invoice.currency == "USDT":
            units = usdt_invoice_units(invoice)
            if deposit.units < units:
                checkout.state = "deposit_review"
                db.commit()
                raise PaymentInitError("USDT deposit is short.", 409)
            if expected_units != units or not minimum_kobo or minimum_kobo < 1:
                raise PaymentInitError("Confirm invoice units and minimum NGN credit.", 409)
            quote = fetch_exact_input_quote(settings, units)
            if quote.amount_kobo < minimum_kobo:
                raise PaymentInitError("Fresh NGN quote is below the approved minimum.", 409)
            if quote.required_units != units or not quote.exact_input:
                raise PaymentInitError("USDT conversion quantity changed.", 409)
            total = quote.amount_kobo
            check_usdt_collection(db, invoice, total)
        else:
            quote = _target_quote(checkout.reference, total)
        if not quote.covers_deposit(deposit.units, datetime.now(timezone.utc)):
            checkout.state = "deposit_review"
            db.commit()
            raise PaymentInitError("The deposit does not cover a fresh quote; review is required.", 409)
        reference = f"trade-{checkout.reference}"
        intent = {
            "asset": quote.asset,
            "reference": reference, "transaction_id": deposit.transaction_id, "quote_id": quote.id,
            "amount_kobo": total, "units": quote.required_units, "price": quote.price,
            "surplus_units": deposit.units - quote.required_units,
            "expires_at": quote.expires_at.isoformat(), "reviewer_id": reviewer_id,
        }
        if invoice.currency == "USDT":
            from app.utils.feature_gate import platform_fee_kobo

            fee = platform_fee_kobo(Decimal(total) / 100)
            if not 0 <= fee < total:
                raise PaymentInitError("Invalid USDT protection fee.", 409)
            intent["fee_kobo"] = fee
            checkout.amount_kobo = total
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
    asset = reserved_asset(checkout.reference)
    if (not asset or intent.get("asset", "USDT") != asset or intent["amount_kobo"] != checkout.amount_kobo
            or intent["reference"] != f"trade-{checkout.reference}"):
        db.rollback()
        raise PaymentInitError("Conversion evidence does not match the reservation.", 409)
    try:
        quote = UsdtQuote(
            intent["quote_id"], intent["amount_kobo"], intent["units"],
            datetime.fromisoformat(intent["expires_at"]), intent["price"],
            exact_input="fee_kobo" in intent, asset=asset,
        )
        verify_conversion_credit(settings, intent["order_id"], quote)
    except BitnobLiveError:
        db.rollback()
        raise
    if checkout.state == "conversion_pending":
        from app.services.invoice_service import build_invoice_service

        total = _protected_total(db, invoice, checkout.reference)
        if invoice.currency == "USDT":
            from app.services.escrow_service import create_order_escrow

            deposit = db.get(BitnobLiveDeposit, intent["transaction_id"])
            if (
                not deposit or deposit.invoice_id != invoice.id
                or quote.required_units != usdt_invoice_units(invoice)
                or deposit.units != quote.required_units + intent["surplus_units"]
                or intent["surplus_units"] < 0 or quote.amount_kobo != checkout.amount_kobo
                or not 0 <= intent["fee_kobo"] < quote.amount_kobo
            ):
                db.rollback()
                raise PaymentInitError("USDT credit no longer matches this invoice.", 409)
            try:
                seller = check_usdt_collection(db, invoice, quote.amount_kobo)
                create_order_escrow(
                    db, invoice=invoice, seller=seller, gross_naira=Decimal(quote.amount_kobo) / 100,
                    customer_lat=None, customer_lng=None, no_delivery=True,
                    checkout_fee_kobo=intent["fee_kobo"], commit=False,
                )
                invoice.platform_fee_kobo = intent["fee_kobo"]
            except PaymentInitError:
                db.rollback()
                raise
        elif total != checkout.amount_kobo:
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

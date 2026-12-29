from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.rate_limit import limiter
from app.core.config import settings
from app.db.session import get_db
from app.models import models, schemas
from app.services import exchange_rate, invoice_pdf_share, tickets, usd_checkout
from app.services.invoice_service import build_invoice_service
from app.services.payment_provenance import payment_confirmation
from app.storage.s3_client import s3_client
from app.utils.invoice_assets import checkout_assets, reserved_asset
from app.utils.invoice_delivery import hide_merchant_bank, invoice_has_contact, is_online_only

router = APIRouter(tags=["invoices-public"])


class CheckoutRequest(BaseModel):
    bank_transfer_only: bool = False
    quote_token: str | None = Field(default=None, max_length=2048)


def _usd_estimate(amount: Decimal) -> str | None:
    observation = exchange_rate.get_checkout_rate()
    if observation is None:
        return None
    return str((Decimal(str(amount)) / observation.rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _tracking_url(invoice, db: Session | None) -> str | None:
    from app.services.storefront_orders import tracking_url

    if db is None or getattr(invoice, "id", None) is None:
        return None
    from sqlalchemy import or_

    request = models.StorefrontRequest
    token = db.query(request.tracking_token).filter(
        or_(request.invoice_id == invoice.id, request.balance_invoice_id == invoice.id),
    ).scalar()
    return tracking_url(token)


def _public_invoice_payload(invoice, issuer, db: Session | None = None) -> dict[str, object]:
    customer_name = getattr(invoice.customer, "name", None) if invoice.customer else None
    lines_data = [
        {"description": ln.description, "quantity": ln.quantity, "unit_price": ln.unit_price}
        for ln in (invoice.lines or [])
    ]

    # Stored presigned URLs expire, so re-presign from the stable object key.
    from app.storage.s3_client import s3_client

    def _fresh_url(stored: str | None) -> str | None:
        if not stored:
            return None
        key = s3_client.extract_key_from_url(stored)
        if key:
            return s3_client.get_presigned_url(key, expires_in=3600) or stored
        return stored

    logo_url = _fresh_url(getattr(issuer, "logo_url", None))

    # Paid invoices expose their receipt (and invoice PDF, when one exists) so
    # the customer can download it right on the pay page. Nothing is exposed
    # before payment — online-only invoices have no invoice PDF at all.
    is_paid = invoice.status == "paid"
    receipt_pdf_url = _fresh_url(getattr(invoice, "receipt_pdf_url", None)) if is_paid else None
    pdf_url = _fresh_url(getattr(invoice, "pdf_url", None)) if is_paid else None

    only_online = is_online_only(
        issuer,
        has_contact=invoice_has_contact(invoice),
        channel=getattr(invoice, "channel", None),
    )
    currency = getattr(invoice, "currency", "NGN") or "NGN"
    # Online checkout charges the full amount, so a part-paid invoice is settled by transfer only.
    part_paid = (getattr(invoice, "amount_paid", None) or 0) > 0
    usd_available = usd_checkout.eligible(invoice, issuer) and not part_paid
    from app.services.bitnob_checkout import available as bitnob_available

    bitnob_reserved = bool(invoice.bitnob_checkout_reference)
    selected = reserved_asset(invoice.bitnob_checkout_reference) if invoice.status == "pending" else None
    coins = []
    if currency in ("NGN", "USDT") and invoice.status == "pending" and not part_paid and bitnob_available(issuer):
        coins = checkout_assets() if currency == "NGN" else ["USDT"]
        if bitnob_reserved:
            coins = [coin for coin in coins if coin == selected]
        elif currency == "NGN":
            from app.services.bitnob_live import supported_deposit_total

            total = int(invoice.amount * 100)
            if db is not None:
                hold = db.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one_or_none()
                if hold is not None:
                    total = hold.gross_kobo + hold.fee_kobo + (hold.delivery_fee_kobo or 0)
                elif invoice.channel == "storefront":
                    coins = []
            if not supported_deposit_total(total):
                coins = []
    only_online = only_online or usd_available or bitnob_reserved or currency == "USDT" or invoice.status == "cancelled"
    from app.services.flutterwave_subaccount_service import split_settlement_frozen
    from app.services.merchant_payment_policy import (
        merchant_cards_available,
        merchant_collection_provider,
        merchant_uses_platform_balance,
        public_verification,
    )

    flutterwave = merchant_collection_provider(issuer) == "flutterwave"
    platform_balance = merchant_uses_platform_balance(issuer)
    online_enabled = bool(
        invoice.status != "cancelled" and not bitnob_reserved and not part_paid and issuer.online_payments_active
        and (settings.FLUTTERWAVE_SECRET if flutterwave else settings.PAYSTACK_SECRET)
        and (platform_balance or only_online or (issuer.paystack_subaccount_active and issuer.paystack_subaccount_code))
        and currency.upper() == "NGN"
        and (not platform_balance or settings.ESCROW_ENABLED)
        and (not platform_balance or not split_settlement_frozen(issuer))
    )
    international = bool(
        online_enabled and (not only_online or platform_balance)
        and merchant_cards_available(issuer)
    )
    only_online = (
        only_online or online_enabled or hide_merchant_bank(issuer)
        or getattr(invoice, "legacy_bank_hidden", False)
        or getattr(invoice, "online_fee_kobo", None) is not None
    )
    if only_online:
        # Older documents can contain direct transfer instructions.
        pdf_url = None
    return {
        "invoice_id": invoice.invoice_id,
        "display_number": getattr(invoice, "display_number", None),
        "cards_available": international,
        "usd_estimate": _usd_estimate(invoice.amount) if international and invoice.status == "pending" else None,
        "amount": invoice.amount,
        "amount_paid": getattr(invoice, "amount_paid", None) if part_paid else None,
        "balance_due": getattr(invoice, "balance_due", None) if part_paid else None,
        "currency": getattr(invoice, "currency", "NGN") or "NGN",
        "status": invoice.status,
        "due_date": invoice.due_date,
        "created_at": invoice.created_at,
        "paid_at": invoice.paid_at,
        "payment_reference": getattr(invoice, "payment_reference", None)
        if getattr(invoice, "invoice_type", "revenue") == "revenue" else None,
        "payment_confirmation": payment_confirmation(invoice, db),
        "tracking_url": _tracking_url(invoice, db),
        "has_tickets": tickets.has_tickets(db, invoice),
        "customer_name": customer_name,
        "business_name": getattr(issuer, "business_name", None),
        **public_verification(issuer),
        "business_logo_url": logo_url,
        # Online-only invoices never expose bank details so they cannot be paid
        # offline (which would bypass the platform commission).
        "bank_name": None if only_online else getattr(issuer, "bank_name", None),
        "account_number": None if only_online else getattr(issuer, "account_number", None),
        "account_name": None if only_online else getattr(issuer, "account_name", None),
        "online_payments_enabled": online_enabled,
        "crypto_assets": coins,
        "crypto_reserved_asset": selected,
        "usdt_checkout_available": "USDT" in coins,
        "usdt_checkout_reserved": selected == "USDT",
        "usd_ngn_checkout_available": usd_available,
        "international_cards_available": international,
        "online_only": only_online,
        "pdf_url": pdf_url,
        "receipt_pdf_url": receipt_pdf_url,
        "lines": lines_data,
    }


@router.get("/pdf-share/{token}", response_class=Response)
@limiter.limit("120/minute")
def get_shared_invoice_pdf(request: Request, token: str, db: Session = Depends(get_db)) -> Response:
    invoice_id = invoice_pdf_share.resolve_token(token)
    invoice = db.query(models.Invoice).filter_by(invoice_id=invoice_id).one_or_none() if invoice_id else None
    if invoice is None or not invoice_pdf_share.can_share(invoice):
        raise HTTPException(status_code=404, detail="PDF link expired or unavailable.")
    document = s3_client.download_bytes(f"invoices/{invoice.invoice_id}.pdf")
    if document is None:
        raise HTTPException(status_code=503, detail="PDF temporarily unavailable.")
    return Response(
        document,
        media_type="application/pdf",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'inline; filename="{invoice.display_number}.pdf"',
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/{invoice_id}", response_model=schemas.InvoicePublicOut)
@limiter.limit("15/minute")
def get_invoice_public(request: Request, invoice_id: str, db: Session = Depends(get_db)) -> schemas.InvoicePublicOut:
    svc = build_invoice_service(db)
    try:
        invoice, issuer = svc.get_public_invoice(invoice_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return schemas.InvoicePublicOut.model_validate(_public_invoice_payload(invoice, issuer, db))


@router.post("/{invoice_id}/confirm-transfer", response_model=schemas.InvoicePublicOut)
@limiter.limit("3/minute")
def confirm_transfer(request: Request, invoice_id: str, db: Session = Depends(get_db)) -> schemas.InvoicePublicOut:
    svc = build_invoice_service(db)
    try:
        invoice, issuer = svc.get_public_invoice(invoice_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if (
        hide_merchant_bank(issuer)
        or invoice.legacy_bank_hidden
        or invoice.online_fee_kobo is not None
        or getattr(invoice, "currency", None) == "USDT"
        or usd_checkout.eligible(invoice, issuer)
        or is_online_only(
            issuer, has_contact=invoice_has_contact(invoice), channel=getattr(invoice, "channel", None)
        )
    ):
        raise HTTPException(status_code=400, detail="This invoice must be paid online.")

    try:
        svc.confirm_transfer(invoice_id)
        invoice, issuer = svc.get_public_invoice(invoice_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return schemas.InvoicePublicOut.model_validate(_public_invoice_payload(invoice, issuer, db))


@router.get("/{invoice_id}/ngn-quote")
@limiter.limit("10/minute")
def get_ngn_quote(request: Request, response: Response, invoice_id: str, db: Session = Depends(get_db)) -> dict:
    response.headers["Cache-Control"] = "no-store"
    try:
        invoice, issuer = build_invoice_service(db).get_public_invoice(invoice_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not usd_checkout.eligible(invoice, issuer):
        raise HTTPException(status_code=409, detail="NGN checkout is unavailable for this invoice.")
    escrow = db.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one_or_none()
    if escrow:
        previous = usd_checkout.reserved_transaction(db, escrow)
        meta = previous.payment_metadata if previous else None
        if meta and meta.get("usd_checkout") and meta.get("authorization_url") and escrow.status == "pending":
            return {**meta["usd_checkout"], "resume": True}
        raise HTTPException(status_code=409, detail="A checkout is already reserved. Check again or contact support.")
    result = usd_checkout.issue_quote(invoice)
    if result is None:
        raise HTTPException(status_code=503, detail="An NGN quote is unavailable right now. Please try again later.")
    quote, token = result
    return {**quote, "quote_token": token, "resume": False}


@router.post("/{invoice_id}/usdt")
@limiter.limit("5/minute")
def initialize_usdt(request: Request, response: Response, invoice_id: str, db: Session = Depends(get_db)) -> dict:
    return _initialize_crypto(response, invoice_id, db, "USDT")


@router.post("/{invoice_id}/crypto/{asset}")
@limiter.limit("5/minute")
def initialize_crypto(request: Request, response: Response, invoice_id: str, asset: str,
                      db: Session = Depends(get_db)) -> dict:
    result = _initialize_crypto(response, invoice_id, db, asset)
    if "estimated_usdt_units" in result:
        result["estimated_units"] = result.pop("estimated_usdt_units")
    return {**result, "asset": asset}


def _initialize_crypto(response: Response, invoice_id: str, db: Session, asset: str) -> dict:
    from app.models.models import BitnobLiveCheckout
    from app.services.bitnob_checkout import available, prepare_checkout, public_status
    from app.services.bitnob_live import BitnobLiveError
    from app.services.invoice_payment_service import PaymentInitError

    response.headers["Cache-Control"] = "no-store"
    try:
        invoice, issuer = build_invoice_service(db).get_public_invoice(invoice_id)
    except ValueError as exc:
        raise HTTPException(404, "Invoice not found.") from exc
    if invoice.status == "cancelled":
        raise HTTPException(409, "This invoice is cancelled. Do not send funds.")
    if invoice.bitnob_checkout_reference and reserved_asset(invoice.bitnob_checkout_reference) != asset:
        raise HTTPException(409, "A different coin is reserved. Refresh the invoice.")
    if not available(issuer) or asset not in checkout_assets():
        existing = db.get(BitnobLiveCheckout, invoice.id) if invoice.bitnob_checkout_reference else None
        if existing and existing.reference == invoice.bitnob_checkout_reference:
            return {"state": "paused", "reference": existing.reference, "amount_kobo": existing.amount_kobo}
        raise HTTPException(404, "This coin is unavailable.")
    if not invoice.bitnob_checkout_reference:
        tickets.hold_for_payment(db, invoice)
    try:
        return public_status(prepare_checkout(db, invoice, issuer, asset=asset))
    except PaymentInitError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc
    except BitnobLiveError as exc:
        raise HTTPException(503, "Crypto instructions need review. Do not send funds.") from exc


@router.post("/{invoice_id}/pay")
@limiter.limit("5/minute")
async def initialize_invoice_payment(
    request: Request, invoice_id: str, db: Session = Depends(get_db), checkout: CheckoutRequest | None = None,
) -> dict:
    """
    Public: start an online payment on the configured merchant collection rail.
    Reuses the shared invoice_payment_service.
    """
    from app.services.invoice_payment_service import (
        PaymentInitError,
        start_invoice_payment,
    )

    svc = build_invoice_service(db)
    try:
        invoice, issuer = svc.get_public_invoice(invoice_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # If this storefront order was set up as a buyer-protection HOLD, the retry
    # (e.g. after the customer cancelled at checkout) MUST use the same held
    # collection rail — not the default Paystack subaccount split. Otherwise the
    # money would bypass escrow and settle straight to the seller. A pending
    # escrow row means "this order is held".
    from app.models import models as _models

    held_escrow = (
        db.query(_models.StorefrontOrderEscrow)
        .filter(
            _models.StorefrontOrderEscrow.invoice_id == invoice.id,
        )
        .first()
    )
    if invoice.channel == "storefront" and settings.ESCROW_ENABLED and held_escrow is None:
        raise HTTPException(
            status_code=409,
            detail="Buyer protection is not ready for this order. Please return to the store and try again.",
        )
    if held_escrow is not None and held_escrow.status != "pending":
        raise HTTPException(
            status_code=409,
            detail="This checkout is no longer payable. Check your order status or create a new order.",
        )
    held = held_escrow is not None
    # Re-derive the buyer's full charge (goods + service fee + delivery) from the
    # held escrow so a retry charges exactly what the first attempt did. The
    # invoice itself only records the seller's goods value.
    charge_kobo: int | None = None
    if held_escrow is not None:
        charge_kobo = (
            int(held_escrow.gross_kobo or 0)
            + int(getattr(held_escrow, "fee_kobo", 0) or 0)
            + int(getattr(held_escrow, "delivery_fee_kobo", 0) or 0)
        )

    tickets.hold_for_payment(db, invoice)
    try:
        return await start_invoice_payment(
            db, invoice, issuer, hold=held, charge_amount_kobo=charge_kobo,
            quote_token=checkout.quote_token if checkout else None,
            bank_transfer_only=bool(checkout and checkout.bank_transfer_only),
        )
    except PaymentInitError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/{invoice_id}/verify")
@limiter.limit("15/minute")
async def verify_invoice_payment(
    request: Request,
    invoice_id: str,
    reference: str,
    db: Session = Depends(get_db),
) -> dict:
    """Reconcile a checkout return on its original collecting rail, including escrow."""
    from app.api.routes_webhooks import (
        _handle_flutterwave_invoice_payment,
        _handle_paystack_invoice_payment,
    )
    from app.models.payment_models import PaymentTransaction

    svc = build_invoice_service(db)
    try:
        invoice, _issuer = svc.get_public_invoice(invoice_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    txn = db.query(PaymentTransaction).filter(PaymentTransaction.reference == reference).one_or_none()
    meta_invoice = (txn.payment_metadata or {}).get("invoice_id") if txn else None
    if txn is None or not reference.startswith("INVPAY-") or meta_invoice != invoice.invoice_id:
        raise HTTPException(status_code=400, detail="Payment reference does not belong to this invoice.")

    collector = (txn.payment_metadata or {}).get("collector", "paystack")
    if collector == "flutterwave":
        handler = _handle_flutterwave_invoice_payment
        payload = {"event": "charge.completed", "data": {"tx_ref": reference, "status": "successful"}}
    elif collector == "paystack":
        handler = _handle_paystack_invoice_payment
        payload = {"event": "charge.success", "data": {"reference": reference}}
    else:
        raise HTTPException(status_code=503, detail="Payment provider requires reconciliation. Contact support.")
    result = await run_in_threadpool(handler, payload, db, None)
    if result.get("status") == "error":
        raise HTTPException(status_code=409, detail="Payment could not be confirmed. Please contact support.")
    db.refresh(invoice)
    return {"status": invoice.status}

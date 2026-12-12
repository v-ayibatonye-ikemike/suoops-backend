"""
Shared invoice online-payment service.

Single source of truth for merchant checkout on the configured collection rail.
Reused by public invoice links, storefront checkout and WhatsApp. Wallet funding
and manual invoice fees remain separate from customer collections.
"""

from __future__ import annotations

import logging
import uuid

import httpx
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.models.payment_models import (
    PaymentProvider,
    PaymentStatus,
    PaymentTransaction,
)
from app.services.paystack_http import paystack_async_client

logger = logging.getLogger(__name__)


class PaymentInitError(Exception):
    """Raised when an invoice payment cannot be initialized."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


async def start_invoice_payment(
    db: Session,
    invoice,
    issuer,
    hold: bool = False,
    charge_amount_kobo: int | None = None,
) -> dict:
    """
    Initialize a payment for ``invoice`` on the configured collecting rail.

    When ``hold`` is True (storefront escrow for an untrusted seller), the payment
    is collected to the SuoOps balance WITHOUT the subaccount split, so the
    seller's share is held until the buyer-protection window releases it (paid
    out later via a Transfer). Otherwise it splits to the seller's subaccount and
    settles normally.

    ``charge_amount_kobo`` lets the caller charge the buyer MORE than
    ``invoice.amount`` — storefront orders add the platform service fee (and any
    delivery) on top, while ``invoice.amount`` stays the seller's goods value so
    revenue/tax reporting is never inflated. Defaults to ``invoice.amount``.

    Returns ``{authorization_url, reference, amount}``. Raises PaymentInitError
    with a user-safe message + HTTP status on any failure.
    """
    if invoice.status in {"paid", "cancelled"}:
        raise PaymentInitError(f"Invoice is already {invoice.status}", 400)

    currency = (getattr(invoice, "currency", "NGN") or "NGN").upper()
    if currency != "NGN":
        raise PaymentInitError(
            "Online checkout supports naira-priced invoices only. Foreign cards are charged the NGN equivalent "
            "by their issuing bank; foreign-currency invoices are not converted automatically.",
            400,
        )

    if not issuer.online_payments_active:
        raise PaymentInitError("This business has not enabled online payments yet.", 409)

    amount = invoice.amount
    if amount is None or amount <= 0:
        raise PaymentInitError("Invoice has no payable amount", 400)

    # The buyer's charge can exceed the invoice's merchandise value: a storefront
    # order adds the platform service fee (+ any delivery) on top, while
    # invoice.amount stays the seller's goods value so revenue/tax reporting is
    # never inflated. Ordinary payments charge exactly invoice.amount.
    charge_kobo = (
        int(charge_amount_kobo) if charge_amount_kobo is not None and int(charge_amount_kobo) > 0 else int(amount * 100)
    )

    flutterwave = settings.ESCROW_COLLECTOR_PROVIDER == "flutterwave" and (
        hold or settings.FLUTTERWAVE_SELLER_SPLITS_ENABLED
    )
    if not (settings.FLUTTERWAVE_SECRET if flutterwave else settings.PAYSTACK_SECRET):
        raise PaymentInitError("Online payments are not configured", 503)

    subaccount_code = None
    if flutterwave and not hold:
        from app.services.flutterwave_subaccount_service import (
            FlutterwaveSubaccountError,
            FlutterwaveSubaccountService,
        )

        try:
            subaccount_code = await run_in_threadpool(
                FlutterwaveSubaccountService(db).ensure_subaccount, issuer, for_checkout=True,
            )
        except FlutterwaveSubaccountError as exc:
            db.rollback()
            raise PaymentInitError(str(exc), 409) from exc
    elif not flutterwave and not hold and not (
        issuer.paystack_subaccount_active and issuer.paystack_subaccount_code
    ):
        raise PaymentInitError("This business needs to enable its settlement account.", 409)

    # Platform commission via the gateway's flat transaction_charge:
    #  - Storefront orders never touch the wallet, so checkout collects the fee.
    #  - Business invoices already had the 3% debited from the wallet at creation,
    #    so checkout takes no additional platform commission.
    from app.utils.feature_gate import platform_fee_kobo

    is_storefront = getattr(invoice, "channel", None) == "storefront"
    commission_kobo = min(platform_fee_kobo(amount), int(amount * 100)) if is_storefront else 0

    customer = getattr(invoice, "customer", None)
    customer_email = (
        (customer.email if customer and customer.email else None)
        or (f"{customer.phone}@suoops.com" if customer and customer.phone else None)
        or f"invoice-{invoice.invoice_id}@suoops.com"
    )

    reference = f"INVPAY-{invoice.invoice_id}-{uuid.uuid4().hex[:8].upper()}"

    # plan_before/plan_after are legacy NOT NULL columns from the old
    # subscription model. An invoice payment isn't a plan change, so record the
    # issuer's current plan for both.
    issuer_plan = getattr(getattr(issuer, "plan", None), "value", None) or "free"

    transaction = PaymentTransaction(
        user_id=issuer.id,
        reference=reference,
        amount=charge_kobo,  # kobo — the total the buyer is charged
        currency=currency,
        plan_before=issuer_plan,
        plan_after=issuer_plan,
        provider=PaymentProvider.FLUTTERWAVE if flutterwave and not hold else PaymentProvider.PAYSTACK,
        status=PaymentStatus.PENDING,
        customer_email=customer_email,
        customer_phone=customer.phone if customer else None,
        payment_metadata={
            "payment_type": "invoice_payment",
            "invoice_id": invoice.invoice_id,
            "issuer_id": issuer.id,
        },
    )
    db.add(transaction)
    db.commit()

    if subaccount_code:
        from app.services.collections.base import CollectionError
        from app.services.collections.flutterwave import FlutterwaveCollectionProvider

        meta = dict(transaction.payment_metadata or {})
        meta.update(
            collector="flutterwave", settlement_mode="seller_split", settlement_subaccount=subaccount_code,
        )
        transaction.payment_metadata = meta
        db.commit()
        try:
            charge = await run_in_threadpool(
                FlutterwaveCollectionProvider().initialize_split_charge,
                amount_kobo=charge_kobo,
                reference=reference,
                customer_email=customer_email,
                customer_phone=customer.phone if customer else None,
                customer_name=getattr(customer, "name", None) if customer else None,
                callback_url=f"{settings.FRONTEND_URL}/pay/{invoice.invoice_id}?ref={reference}",
                narration=f"Invoice {invoice.invoice_id}",
                metadata=meta,
                subaccount_code=subaccount_code,
                commission_kobo=commission_kobo,
            )
        except CollectionError as exc:
            transaction.status = PaymentStatus.FAILED
            db.commit()
            logger.warning("Flutterwave split checkout unavailable ref=%s error_type=%s", reference, type(exc).__name__)
            raise PaymentInitError("Payment gateway error. Please try again.", 502) from exc
        return {
            "authorization_url": charge.authorization_url,
            "reference": reference,
            "amount": float(charge_kobo) / 100,
        }

    # Escrow-hold collections are pluggable (Paystack default, Flutterwave
    # optional): collect the FULL amount to the platform/payout balance so it can
    # be held and released later. The collector is recorded on the transaction so
    # a refund follows the same rail.
    if hold:
        from app.services.collections import CollectionError, get_collection_provider

        collector = get_collection_provider()
        meta = dict(transaction.payment_metadata or {})
        meta["collector"] = collector.name
        transaction.payment_metadata = meta
        db.commit()
        try:
            charge = collector.initialize_hold_charge(
                amount_kobo=charge_kobo,
                reference=reference,
                customer_email=customer_email,
                customer_phone=customer.phone if customer else None,
                customer_name=getattr(customer, "name", None) if customer else None,
                callback_url=f"{settings.FRONTEND_URL}/pay/{invoice.invoice_id}?ref={reference}",
                narration=f"Storefront order — invoice {invoice.invoice_id}",
                metadata={
                    "payment_type": "invoice_payment",
                    "invoice_id": invoice.invoice_id,
                    "issuer_id": issuer.id,
                    "escrow_hold": True,
                    "collector": collector.name,
                },
            )
        except CollectionError as exc:
            transaction.status = PaymentStatus.FAILED
            db.commit()
            logger.error("Escrow collection init error (ref=%s): %s", reference, exc)
            raise PaymentInitError("Payment gateway error. Please try again.", 502) from exc
        return {
            "authorization_url": charge.authorization_url,
            "reference": reference,
            "amount": float(charge_kobo) / 100,
        }

    # Normal (non-hold) path: split to the seller's Paystack subaccount — they bear
    # the Paystack fee, SuoOps keeps the commission via transaction_charge.
    try:
        async with paystack_async_client(timeout=15.0) as client:
            init_payload = {
                "email": customer_email,
                "amount": charge_kobo,
                "currency": currency,
                "reference": reference,
                "callback_url": f"{settings.FRONTEND_URL}/pay/{invoice.invoice_id}?ref={reference}",
                "metadata": {
                    "payment_type": "invoice_payment",
                    "invoice_id": invoice.invoice_id,
                    "issuer_id": issuer.id,
                    "escrow_hold": hold,
                },
                "subaccount": issuer.paystack_subaccount_code,
                "bearer": "subaccount",
                "transaction_charge": commission_kobo,
            }
            resp = await client.post(
                "https://api.paystack.co/transaction/initialize",
                headers={
                    "Authorization": f"Bearer {settings.PAYSTACK_SECRET}",
                    "Content-Type": "application/json",
                },
                json=init_payload,
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        transaction.status = PaymentStatus.FAILED
        db.commit()
        logger.error("Paystack invoice-pay init error (ref=%s): %s", reference, exc)
        raise PaymentInitError("Payment gateway error. Please try again.", 502) from exc

    if not data.get("status"):
        transaction.status = PaymentStatus.FAILED
        db.commit()
        raise PaymentInitError(data.get("message", "Payment initialization failed"), 502)

    return {
        "authorization_url": data["data"]["authorization_url"],
        "reference": reference,
        "amount": float(charge_kobo) / 100,
    }

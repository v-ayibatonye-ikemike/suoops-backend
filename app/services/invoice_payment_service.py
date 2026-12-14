"""
Shared invoice online-payment service.

Single source of truth for merchant checkout on the selected merchant collection rail.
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
from app.services.merchant_payment_policy import (
    business_payout_pending,
    merchant_cards_available,
    merchant_collection_provider,
    merchant_tier,
    merchant_uses_platform_balance,
)
from app.services.paystack_http import paystack_async_client

logger = logging.getLogger(__name__)


class PaymentInitError(Exception):
    """Raised when an invoice payment cannot be initialized."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _prepare_invoice_collection(db: Session, invoice, issuer, *, collector_name: str, split: bool = False):
    from app.models import models
    from app.services.escrow_service import (
        collection_limit_error,
        create_order_escrow,
        lock_collection_seller,
        seller_velocity_hold_reason,
    )

    locked = db.query(models.Invoice).filter_by(id=invoice.id).populate_existing().with_for_update().one()
    issuer = lock_collection_seller(db, issuer.id)
    from app.services.flutterwave_subaccount_service import split_settlement_frozen

    db.expire(issuer, ["merchant_verifications", "tax_profile"])
    if merchant_collection_provider(issuer) != collector_name:
        db.rollback()
        raise PaymentInitError("Merchant payment eligibility changed. Please retry checkout.", 409)
    if (
        locked.issuer_id != issuer.id
        or not issuer.online_payments_active
        or (not split and split_settlement_frozen(issuer))
        or not (issuer.bank_name and issuer.account_number and issuer.account_name)
    ):
        db.rollback()
        raise PaymentInitError("Online payments are disabled or temporarily paused for this business.", 409)
    if locked.status in {"paid", "cancelled"}:
        db.rollback()
        raise PaymentInitError(f"Invoice is already {locked.status}", 400)
    if locked.amount is None or locked.amount <= 0:
        db.rollback()
        raise PaymentInitError("Invoice has no payable amount", 400)
    escrow = (
        db.query(models.StorefrontOrderEscrow)
        .filter_by(invoice_id=locked.id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if escrow is not None and (escrow.status != "pending" or escrow.seller_id != issuer.id):
        db.rollback()
        raise PaymentInitError("This checkout is no longer payable. Check its payment status.", 409)
    gross = int(locked.amount * 100)
    if (locked.currency or "NGN").upper() != "NGN" or (escrow is not None and gross != escrow.gross_kobo):
        db.rollback()
        raise PaymentInitError("The invoice changed after checkout was prepared. Please contact the business.", 409)
    if error := collection_limit_error(db, issuer, gross, locked.id):
        db.rollback()
        raise PaymentInitError(error, 409)
    reason = seller_velocity_hold_reason(db, issuer, locked.amount)
    if split and escrow is None and not (locked.channel == "storefront" and settings.ESCROW_ENABLED):
        if reason or business_payout_pending(issuer) or not (
            issuer.paystack_subaccount_active and issuer.paystack_subaccount_code
        ):
            db.rollback()
            raise PaymentInitError("Online settlement is temporarily unavailable for this business.", 409)
        # Keep the seller lock until the caller commits the pending split.
        return None
    if escrow is None:
        if locked.channel == "storefront":
            db.rollback()
            raise PaymentInitError("Buyer protection is not ready for this order.", 409)
        escrow = create_order_escrow(
            db, invoice=locked, seller=issuer, gross_naira=locked.amount,
            customer_lat=None, customer_lng=None, no_delivery=True, checkout_fee_kobo=0,
            review_reason=reason, commit=False,
        )
    if reason:
        issuer.flagged_for_review = True
        escrow.held_for_review = True
        escrow.review_reason = escrow.review_reason or reason
    db.commit()
    return escrow


async def start_invoice_payment(
    db: Session,
    invoice,
    issuer,
    hold: bool = False,
    charge_amount_kobo: int | None = None,
) -> dict:
    """
    Initialize a payment for ``invoice`` on the configured collecting rail.

    Flutterwave collects to the existing platform balance, with a durable payout
    record before checkout. Storefront protection is preserved. Ordinary invoice
    checkout adds no platform fee: its manual fee was already paid from the wallet.
    Legacy Paystack-only deployments retain their historical subaccount collection.
    Trust-routed collections on either rail retain platform-balance protection.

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

    collector_name = merchant_collection_provider(issuer)
    flutterwave = collector_name == "flutterwave"
    platform_balance = merchant_uses_platform_balance(issuer)
    if not (settings.FLUTTERWAVE_SECRET if flutterwave else settings.PAYSTACK_SECRET):
        raise PaymentInitError("Online payments are not configured", 503)

    if platform_balance:
        from app.services.flutterwave_subaccount_service import split_settlement_frozen

        if not settings.ESCROW_ENABLED:
            raise PaymentInitError("Online merchant payouts are not configured.", 503)
        if split_settlement_frozen(issuer):
            raise PaymentInitError("Online payments are paused during the settlement-account security cooldown.", 409)
    elif not hold and not (
        issuer.paystack_subaccount_active and issuer.paystack_subaccount_code
    ):
        raise PaymentInitError("This business needs to enable its settlement account.", 409)

    escrow = await run_in_threadpool(
        _prepare_invoice_collection, db, invoice, issuer,
        collector_name=collector_name, split=not (platform_balance or hold),
    )
    if merchant_collection_provider(issuer) != collector_name:
        raise PaymentInitError("Merchant payment eligibility changed. Please retry checkout.", 409)
    hold = escrow is not None
    amount = invoice.amount
    if escrow is not None:
        charge_kobo = int(escrow.gross_kobo) + int(escrow.fee_kobo) + int(escrow.delivery_fee_kobo or 0)
    elif invoice.channel != "storefront" or not charge_amount_kobo:
        charge_kobo = int(amount * 100)
    cards_allowed = merchant_cards_available(issuer)

    # Platform commission via the gateway's flat transaction_charge:
    #  - Storefront orders never touch the wallet, so checkout collects the fee.
    #  - Business invoices already had their manual fee debited from the wallet,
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
        provider=PaymentProvider.FLUTTERWAVE if flutterwave else PaymentProvider.PAYSTACK,
        status=PaymentStatus.PENDING,
        customer_email=customer_email,
        customer_phone=customer.phone if customer else None,
        payment_metadata={
            "payment_type": "invoice_payment",
            "invoice_id": invoice.invoice_id,
            "issuer_id": issuer.id,
            "collector": collector_name,
            "merchant_tier": merchant_tier(issuer),
        },
    )
    db.add(transaction)
    db.commit()

    # Escrow-hold collections are pluggable (Paystack default, Flutterwave
    # optional): collect the FULL amount to the platform/payout balance so it can
    # be held and released later. The collector is recorded on the transaction so
    # a refund follows the same rail.
    if hold:
        from app.services.collections import CollectionError, get_collection_provider_named

        collector = get_collection_provider_named(collector_name)
        meta = dict(transaction.payment_metadata or {})
        meta["collector"] = collector.name
        meta["requires_provider_settlement"] = flutterwave and cards_allowed
        meta["requires_merchant_verification"] = cards_allowed
        transaction.payment_metadata = meta
        db.commit()
        try:
            charge = await run_in_threadpool(
                collector.initialize_hold_charge,
                amount_kobo=charge_kobo,
                reference=reference,
                customer_email=customer_email,
                customer_phone=customer.phone if customer else None,
                customer_name=getattr(customer, "name", None) if customer else None,
                callback_url=f"{settings.FRONTEND_URL}/pay/{invoice.invoice_id}?ref={reference}",
                narration=f"Online payment — invoice {invoice.invoice_id}",
                metadata={
                    "payment_type": "invoice_payment",
                    "invoice_id": invoice.invoice_id,
                    "issuer_id": issuer.id,
                    "escrow_hold": True,
                    "collector": collector.name,
                    "cards_allowed": cards_allowed,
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
                "channels": ["card", "bank_transfer"] if cards_allowed else ["bank_transfer"],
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

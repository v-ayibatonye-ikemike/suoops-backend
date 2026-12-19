"""
Shared invoice online-payment service.

Single source of truth for merchant checkout on the selected merchant collection rail.
Reused by public invoice links, storefront checkout and WhatsApp. Wallet funding
and manual invoice fees remain separate from customer collections.
"""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal

import httpx
import jwt
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.models.payment_models import (
    PaymentProvider,
    PaymentStatus,
    PaymentTransaction,
)
from app.services import usd_checkout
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


def _prepare_invoice_collection(
    db: Session, invoice, issuer, *, collector_name: str, split: bool = False,
    quote_token: str | None = None, defer_commit: bool = False,
):
    from app.models import models
    from app.services.escrow_service import (
        collection_limit_error,
        create_order_escrow,
        lock_collection_seller,
        seller_velocity_hold_reason,
    )

    locked = db.query(models.Invoice).filter_by(id=invoice.id).populate_existing().with_for_update().one()
    if locked.bitnob_checkout_reference:
        db.rollback()
        raise PaymentInitError("This invoice is reserved for USDT checkout.", 409)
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
    if locked.online_fee_kobo is not None:
        from app.utils.invoice_delivery import online_invoice_fee

        # Previously issued invoices locked 1% with a single ₦2,000 cap.
        legacy_fee = min(200_000, (gross + 50) // 100)
        expected_fee = online_invoice_fee(gross, paid_count=locked.pricing_paid_count or 0)
        legacy_match = locked.pricing_paid_count is None and locked.online_fee_kobo == legacy_fee
        if (
            (locked.online_fee_kobo != expected_fee and not legacy_match)
            or locked.currency != "NGN" or locked.channel == "storefront"
            or (escrow and (escrow.fee_kobo or escrow.payout_kobo != gross - locked.online_fee_kobo))
        ):
            db.rollback()
            raise PaymentInitError("The invoice fee changed. Contact support.", 409)
        prior = db.query(PaymentTransaction).filter(
            PaymentTransaction.user_id == issuer.id,
            PaymentTransaction.payment_metadata["invoice_id"].as_string() == locked.invoice_id,
            PaymentTransaction.status.notin_([PaymentStatus.FAILED, PaymentStatus.CANCELLED]),
        ).first()
        if prior:
            url = (prior.payment_metadata or {}).get("authorization_url")
            if (
                prior.status == PaymentStatus.PENDING and url and defer_commit
                and prior.amount == gross and prior.payment_metadata.get("collector") == collector_name
                and prior.payment_metadata.get("online_fee_kobo") == locked.online_fee_kobo
            ):
                return escrow, None, {
                    "authorization_url": url, "reference": prior.reference, "amount": prior.amount / 100,
                    "bank_transfer_only": prior.payment_metadata.get("bank_transfer_only", False),
                }
            db.rollback()
            raise PaymentInitError("A payment attempt is unresolved. Contact support before retrying.", 409)
    quote = None
    currency = (locked.currency or "NGN").upper()
    if currency == "USD" and not split and usd_checkout.eligible(locked, issuer):
        if previous := usd_checkout.reserved_transaction(db, escrow):
            meta = previous.payment_metadata or {}
            existing = meta.get("usd_checkout")
            if existing and quote_token:
                try:
                    same_amount = usd_checkout.read_quote(quote_token, locked)["ngn_kobo"] == existing["ngn_kobo"]
                except jwt.InvalidTokenError:
                    same_amount = False
            else:
                same_amount = bool(existing)
            url = meta.get("authorization_url")
            if same_amount and url and previous.status == PaymentStatus.PENDING:
                return escrow, None, {"authorization_url": url, "reference": previous.reference,
                                      "amount": previous.amount / 100}
            db.rollback()
            raise PaymentInitError("A checkout is already reserved. Refresh the quote or contact support.", 409)
        if escrow is not None:
            db.rollback()
            raise PaymentInitError("This invoice already has a payment record.", 409)
        try:
            quote = usd_checkout.read_quote(quote_token or "", locked)
        except jwt.InvalidTokenError as exc:
            db.rollback()
            raise PaymentInitError("This quote expired or is no longer valid. Get a new quote.", 409) from exc
        gross = quote["ngn_kobo"]
    elif currency != "NGN" or (escrow is not None and gross != escrow.gross_kobo):
        db.rollback()
        raise PaymentInitError("The invoice changed after checkout was prepared. Please contact the business.", 409)
    if error := collection_limit_error(db, issuer, gross, locked.id):
        db.rollback()
        raise PaymentInitError(error, 409)
    gross_naira = Decimal(gross) / 100
    reason = seller_velocity_hold_reason(db, issuer, gross_naira)
    if split and escrow is None and not (locked.channel == "storefront" and settings.ESCROW_ENABLED):
        if reason or business_payout_pending(issuer) or not (
            issuer.paystack_subaccount_active and issuer.paystack_subaccount_code
        ):
            db.rollback()
            raise PaymentInitError("Online settlement is temporarily unavailable for this business.", 409)
        # Keep the seller lock until the caller commits the pending split.
        return None, None, None
    if escrow is None:
        if locked.channel == "storefront":
            db.rollback()
            raise PaymentInitError("Buyer protection is not ready for this order.", 409)
        escrow = create_order_escrow(
            db, invoice=locked, seller=issuer, gross_naira=gross_naira,
            customer_lat=None, customer_lng=None, no_delivery=True, checkout_fee_kobo=0,
            review_reason=reason, commit=False,
        )
    if reason:
        issuer.flagged_for_review = True
        escrow.held_for_review = True
        escrow.review_reason = escrow.review_reason or reason
        if defer_commit and quote is None:
            # Persist the risk hold without creating a gateway attempt or a USDT reservation.
            db.commit()
            raise PaymentInitError("Online settlement is temporarily unavailable for this business.", 409)
    if quote is None and not defer_commit:
        db.commit()
    return escrow, quote, None


def usdt_invoice_units(invoice) -> int:
    cents = invoice.amount
    if (
        invoice.currency != "USDT" or invoice.invoice_type != "revenue"
        or invoice.channel == "storefront" or not cents or cents != int(cents)
        or not 100 <= cents <= (2**63 - 1) // 10_000
    ):
        raise PaymentInitError("Invalid USDT invoice amount or type.", 409)
    return int(cents) * 10_000


def check_usdt_collection(db: Session, invoice, kobo: int):
    from app.models import models
    from app.services.escrow_service import collection_limit_error, lock_collection_seller, seller_velocity_hold_reason
    from app.services.flutterwave_subaccount_service import split_settlement_frozen
    from app.services.merchant_payment_policy import merchant_verified

    usdt_invoice_units(invoice)
    seller = lock_collection_seller(db, invoice.issuer_id)
    db.expire(seller, ["merchant_verifications", "tax_profile"])
    if (
        not settings.ESCROW_ENABLED or not seller.online_payments_active
        or not merchant_verified(seller) or not merchant_uses_platform_balance(seller)
        or split_settlement_frozen(seller) or seller.flagged_for_review
        or not (seller.bank_name and seller.account_number and seller.account_name)
        or db.query(models.StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).with_for_update().first()
    ):
        raise PaymentInitError("USDT collection requires payment review.", 409)
    if error := collection_limit_error(db, seller, kobo, invoice.id):
        raise PaymentInitError(error, 409)
    if seller_velocity_hold_reason(db, seller, Decimal(kobo) / 100):
        seller.flagged_for_review = True
        db.commit()
        raise PaymentInitError("USDT collection requires risk review.", 409)
    return seller


def reserve_bitnob_checkout(
    db: Session, invoice, issuer, *, asset: str = "USDT", deposit_rate: Decimal | None = None,
) -> str:
    from app.models import models
    from app.services.merchant_payment_policy import merchant_verified
    from app.utils.invoice_assets import checkout_assets, reserved_asset

    if settings.ENV != "prod" or not settings.BITNOB_LIVE_CHECKOUT_ENABLED or not settings.ESCROW_ENABLED:
        raise PaymentInitError("Crypto checkout is not available.", 404)
    if asset not in checkout_assets():
        raise PaymentInitError("This coin is not available.", 404)

    locked = db.query(models.Invoice).filter_by(id=invoice.id).populate_existing().with_for_update().one()
    if (
        locked.issuer_id != issuer.id or locked.status != "pending"
        or locked.currency not in ("NGN", "USDT")
        or (locked.currency == "USDT" and asset != "USDT")
        or not merchant_verified(issuer) or not merchant_uses_platform_balance(issuer)
    ):
        db.rollback()
        raise PaymentInitError("This invoice is not eligible for this coin.", 409)
    if locked.currency == "USDT":
        try:
            check_usdt_collection(db, locked, 0)
        except PaymentInitError:
            db.rollback()
            raise
    if locked.bitnob_checkout_reference:
        reference = locked.bitnob_checkout_reference
        db.rollback()
        if reserved_asset(reference) != asset:
            raise PaymentInitError("This invoice is reserved for a different coin.", 409)
        return reference
    # A previous initialization can still succeed remotely, even if its API response failed.
    prior = db.query(PaymentTransaction.id).filter(
        PaymentTransaction.user_id == issuer.id,
        PaymentTransaction.payment_metadata["payment_type"].as_string() == "invoice_payment",
        PaymentTransaction.payment_metadata["invoice_id"].as_string() == locked.invoice_id,
    ).first()
    if prior:
        db.rollback()
        raise PaymentInitError("Another payment has already started for this invoice.", 409)
    if locked.currency == "NGN":
        escrow, _, _ = _prepare_invoice_collection(
            db, locked, issuer, collector_name=merchant_collection_provider(issuer), defer_commit=True,
        )
        if (
            not merchant_verified(issuer) or not merchant_uses_platform_balance(issuer)
            or escrow is None or escrow.held_for_review or escrow.charge_reference or escrow.transfer_reference
        ):
            db.rollback()
            raise PaymentInitError("This invoice needs payment review before crypto checkout.", 409)
        from app.services.bitnob_live import BitnobLiveError, estimate_deposit_units

        total = escrow.gross_kobo + escrow.fee_kobo + (escrow.delivery_fee_kobo or 0)
        try:
            if deposit_rate is None:
                raise BitnobLiveError("Missing pre-reservation rate.")
            estimate_deposit_units(total, asset, deposit_rate)
        except BitnobLiveError as exc:
            db.rollback()
            raise PaymentInitError(
                "This coin is unavailable for this total. Choose another payment method.", 422,
            ) from exc
    reference = f"SUOOPS-{asset}-{uuid.uuid4().hex}"
    locked.bitnob_checkout_reference = reference
    db.commit()
    return reference


async def start_invoice_payment(
    db: Session,
    invoice,
    issuer,
    hold: bool = False,
    charge_amount_kobo: int | None = None,
    *,
    quote_token: str | None = None,
    bank_transfer_only: bool = False,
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
    if currency != "NGN" and not usd_checkout.eligible(invoice, issuer):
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

    escrow, usd_quote, resumed = await run_in_threadpool(
        _prepare_invoice_collection, db, invoice, issuer,
        collector_name=collector_name, split=not (platform_balance or hold),
        quote_token=quote_token, defer_commit=True,
    )
    if resumed:
        db.rollback()
        if resumed.pop("bank_transfer_only", bank_transfer_only) != bank_transfer_only:
            raise PaymentInitError("A checkout is already open. Continue with the original payment method.", 409)
        return resumed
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
    if is_storefront:
        locked_fee = invoice.platform_fee_kobo
        commission_kobo = min(platform_fee_kobo(amount) if locked_fee is None else locked_fee, int(amount * 100))
    else:
        commission_kobo = invoice.online_fee_kobo or 0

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
        currency="NGN",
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
            "online_fee_kobo": invoice.online_fee_kobo,
            "bank_transfer_only": bank_transfer_only,
            **({"usd_checkout": usd_quote, "requires_provider_settlement": True,
                "requires_merchant_verification": True} if usd_quote else {}),
        },
    )
    if usd_quote:
        # Reserve one provider reference while the invoice is still locked.
        escrow.charge_reference = reference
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
        meta["requires_provider_settlement"] = cards_allowed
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
                    "cards_allowed": cards_allowed and not bank_transfer_only,
                },
            )
        except CollectionError as exc:
            if not usd_quote and invoice.online_fee_kobo is None:
                transaction.status = PaymentStatus.FAILED
            db.commit()
            logger.error("Escrow collection init error (ref=%s): %s", reference, exc)
            raise PaymentInitError("Payment gateway error. Please try again.", 502) from exc
        if usd_quote or invoice.online_fee_kobo is not None:
            db.refresh(invoice, with_for_update=True)
            if invoice.status != "pending":
                db.rollback()
                raise PaymentInitError("This invoice is no longer payable.", 409)
            db.refresh(transaction, with_for_update=True)
            transaction.payment_metadata = {**(transaction.payment_metadata or {}),
                                            "authorization_url": charge.authorization_url}
            db.commit()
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
                "channels": (
                    ["card", "bank_transfer"] if cards_allowed and not bank_transfer_only else ["bank_transfer"]
                ),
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
        if invoice.online_fee_kobo is None:
            transaction.status = PaymentStatus.FAILED
        db.commit()
        logger.error("Paystack invoice-pay init error (ref=%s): %s", reference, exc)
        raise PaymentInitError("Payment gateway error. Please try again.", 502) from exc

    if not data.get("status"):
        transaction.status = PaymentStatus.FAILED
        db.commit()
        raise PaymentInitError(data.get("message", "Payment initialization failed"), 502)

    if invoice.online_fee_kobo is not None:
        db.refresh(transaction, with_for_update=True)
        transaction.payment_metadata = {
            **(transaction.payment_metadata or {}), "authorization_url": data["data"]["authorization_url"]
        }
        db.commit()
    return {
        "authorization_url": data["data"]["authorization_url"],
        "reference": reference,
        "amount": float(charge_kobo) / 100,
    }

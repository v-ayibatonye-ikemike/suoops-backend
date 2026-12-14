"""Expiring, invoice-bound authorization to initialize an NGN charge."""

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import TypedDict

import jwt
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import Invoice, StorefrontOrderEscrow, User
from app.models.payment_models import PaymentTransaction
from app.services.exchange_rate import get_checkout_rate
from app.services.flutterwave_subaccount_service import split_settlement_frozen
from app.services.merchant_payment_policy import merchant_cards_available, merchant_collection_provider


class Quote(TypedDict):
    usd_amount: str
    ngn_kobo: int
    rate: str
    rate_source: str
    rate_date: str
    expires_at: int


def eligible(invoice: Invoice, issuer: User) -> bool:
    return bool(
        settings.USD_NGN_CHECKOUT_ENABLED and settings.ESCROW_ENABLED and settings.PAYSTACK_SECRET
        and settings.ESCROW_TRUSTED_COLLECTOR_PROVIDER == "paystack"
        and (invoice.currency or "").upper() == "USD"
        and invoice.invoice_type == "revenue" and invoice.channel != "storefront"
        and invoice.status not in {"paid", "cancelled", "awaiting_confirmation"}
        and invoice.amount and invoice.amount > 0
        and issuer.online_payments_active and issuer.bank_name and issuer.account_number and issuer.account_name
        and merchant_collection_provider(issuer) == "paystack" and merchant_cards_available(issuer)
        and not split_settlement_frozen(issuer)
    )


def issue_quote(invoice: Invoice) -> tuple[Quote, str] | None:
    observation = get_checkout_rate()
    if observation is None:
        return None
    rate = observation.rate
    usd = Decimal(str(invoice.amount))
    kobo = int((usd * rate * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if not 0 < kobo <= 2_147_483_647:
        return None
    expires = int(datetime.now(timezone.utc).timestamp()) + 300
    quote = Quote(
        usd_amount=str(usd), ngn_kobo=kobo, rate=str(rate), expires_at=expires,
        rate_source="CBN NFEM weighted average", rate_date=observation.rate_date.isoformat(),
    )
    token = jwt.encode(
        {**quote, "exp": expires, "aud": "usd-ngn-checkout", "sub": invoice.invoice_id, "issuer": invoice.issuer_id},
        settings.JWT_SECRET,
        algorithm="HS256",
    )
    return quote, token


def read_quote(token: str, invoice: Invoice) -> Quote:
    claims = jwt.decode(
        token, settings.JWT_SECRET, algorithms=["HS256"], audience="usd-ngn-checkout",
        subject=invoice.invoice_id,
        options={"require": [
            "exp", "sub", "issuer", "usd_amount", "ngn_kobo", "rate", "rate_source", "rate_date", "expires_at",
        ]},
    )
    if claims["issuer"] != invoice.issuer_id or Decimal(claims["usd_amount"]) != invoice.amount:
        raise jwt.InvalidTokenError("Invoice amount or issuer changed")
    return Quote(
        usd_amount=claims["usd_amount"], ngn_kobo=claims["ngn_kobo"],
        rate=claims["rate"], rate_source=claims["rate_source"], rate_date=claims["rate_date"],
        expires_at=claims["expires_at"],
    )


def reserved_transaction(db: Session, escrow: StorefrontOrderEscrow | None) -> PaymentTransaction | None:
    if not escrow or not escrow.charge_reference:
        return None
    return db.query(PaymentTransaction).filter_by(
        reference=escrow.charge_reference, user_id=escrow.seller_id,
    ).one_or_none()


def checkout_reserved(db: Session, invoice_id: int) -> bool:
    escrow = db.query(StorefrontOrderEscrow).filter_by(invoice_id=invoice_id).one_or_none()
    return bool(escrow and escrow.charge_reference)

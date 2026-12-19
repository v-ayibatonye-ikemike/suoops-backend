"""NGN estimates and verified Paystack card charges. All amounts are kobo."""

from decimal import Decimal

from app.utils.feature_gate import platform_fee_kobo
from app.utils.invoice_delivery import online_invoice_fee


def quote(target: int, amex: bool, *, paid_count: int = 0) -> dict[str, int]:
    # New online invoice quotes exclude the customer's provider surcharge.
    gross = target
    for _ in range(32):
        # Card type is chosen at Paystack. Keep the legacy quote schema.
        processor = 0
        platform = online_invoice_fee(gross, paid_count=paid_count)
        net = gross - processor - platform
        if net == target:
            return dict(gross_kobo=gross, processor_kobo=processor, platform_kobo=platform, net_kobo=net)
        gross += target - net
    raise ArithmeticError("International price did not converge")


def reconcile_charge(expected: int, paid: int | None, data: dict) -> dict | None:
    """Only a verified requested amount and exact fee can explain a higher charge."""
    if not isinstance(data, dict) or type(expected) is not int or expected <= 0:
        return None
    if type(paid) is not int or paid < expected:
        return None
    requested = data.get("requested_amount")
    fee = data.get("fees")
    if requested is not None and (type(requested) is not int or requested != expected):
        return None
    if fee is not None and (type(fee) is not int or not 0 <= fee < paid):
        return None
    extra = paid - expected
    if extra and (requested != expected or extra != fee):
        return None
    return {
        "requested_kobo": expected,
        "paid_kobo": paid,
        "processor_kobo": fee,
        "customer_fee_kobo": extra,
        "net_kobo": paid - fee if fee is not None else None,
    }


def verified_pricing(data: dict) -> dict:
    auth = data.get("authorization")
    country = auth.get("country_code") if isinstance(auth, dict) else None
    if (
        data.get("channel") != "card" or not isinstance(country, str)
        or len(country) != 2 or not country.isascii() or not country.isalpha()
        or country.upper() in {"XX", "ZZ"}
    ):
        return {"kind": "review"}
    if country.upper() == "NG":
        return {"kind": "domestic"}
    fee = data.get("fees")
    if type(fee) is not int or fee <= 0:
        return {"kind": "review"}
    return {"kind": "international", "processor_kobo": fee}


def apply_pricing(transaction, invoice, escrow) -> None:
    """Run only at the locked pending-to-held transition, never on a retry."""
    meta = transaction.payment_metadata or {}
    pricing = meta.get("verified_pricing")
    if not pricing or pricing.get("kind") == "domestic":
        return
    gross = escrow.gross_kobo
    fee = pricing.get("processor_kobo")
    if (
        pricing.get("kind") != "international" or type(fee) is not int or fee <= 0
        or transaction.user_id != escrow.seller_id or meta.get("invoice_id") != invoice.invoice_id
        or transaction.amount != gross + escrow.fee_kobo + (escrow.delivery_fee_kobo or 0)
    ):
        escrow.held_for_review = True
        escrow.review_reason = "Paystack payment method or fee needs reconciliation"
        return
    if invoice.channel == "storefront":
        platform = credit = escrow.fee_kobo
    elif getattr(invoice, "online_fee_kobo", None) is not None:
        platform = invoice.online_fee_kobo
        credit = 0
    else:
        platform = platform_fee_kobo(Decimal(gross) / 100, channel="storefront")
        credit = min(platform, max(invoice.platform_fee_kobo or 0, 0))
    amounts = meta.get("paystack_amounts")
    if amounts is not None:
        if not isinstance(amounts, dict) or amounts != reconcile_charge(
            transaction.amount, amounts.get("paid_kobo"), {"fees": fee, "requested_amount": transaction.amount}
        ):
            escrow.held_for_review = True
            escrow.review_reason = "Paystack amount breakdown needs reconciliation"
            return
        fee -= amounts["customer_fee_kobo"]
    net = gross - fee - platform + credit
    if net <= 0:
        escrow.held_for_review = True
        escrow.review_reason = "Paystack fees exceed proceeds"
        return
    escrow.payout_kobo = net
    transaction.payment_metadata = {
        **meta,
        "international_fees": dict(
            gross_kobo=gross, processor_kobo=fee, platform_kobo=platform, credit_kobo=credit, net_kobo=net
        ),
    }

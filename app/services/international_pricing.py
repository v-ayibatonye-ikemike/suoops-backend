"""NGN estimates and verified Paystack card charges. All amounts are kobo."""

from decimal import Decimal

from app.utils.feature_gate import platform_fee_kobo


def quote(target: int, amex: bool) -> dict[str, int]:
    # Iterate upwards: the cap jumps at each band, so net is not monotonic.
    gross = target
    for _ in range(32):
        processor = (gross * (45 if amex else 39) + 500) // 1000 + (0 if amex else 10000)
        platform = platform_fee_kobo(Decimal(gross) / 100, channel="storefront")
        net = gross - processor - platform
        if net == target:
            return dict(gross_kobo=gross, processor_kobo=processor, platform_kobo=platform, net_kobo=net)
        gross += target - net
    raise ArithmeticError("International price did not converge")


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
    else:
        platform = platform_fee_kobo(Decimal(gross) / 100, channel="storefront")
        credit = min(platform, max(invoice.platform_fee_kobo or 0, 0))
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

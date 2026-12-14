from types import SimpleNamespace

import pytest

from app.services.international_pricing import apply_pricing, quote, verified_pricing
from app.services.merchant_settlements import international_fees


@pytest.mark.parametrize("amex", [True, False])
@pytest.mark.parametrize("target", [1, 15000000, 47840000, 47840001, 100000000000])
def test_quote(target, amex):
    result = quote(target, amex)
    assert result["net_kobo"] == target
    assert result["gross_kobo"] == target + result["platform_kobo"] + result["processor_kobo"]
    if target == 47840000 and not amex:
        assert result["gross_kobo"] == 50000000
    if target == 47840001 and not amex:
        assert result["platform_kobo"] == 400000


@pytest.mark.parametrize("store", [True, False])
def test_single_fee_and_receipt(store):
    pricing = verified_pricing({"channel": "card", "authorization": {"country_code": "US"}, "fees": 595000})
    escrow = SimpleNamespace(gross_kobo=15000000, seller_id=1, fee_kobo=200000 if store else 0,
                             delivery_fee_kobo=0, charge_reference="INVPAY-1")
    invoice = SimpleNamespace(invoice_id="1", channel="storefront" if store else "manual", platform_fee_kobo=40000)
    tx = SimpleNamespace(payment_metadata={"verified_pricing": pricing, "invoice_id": "1"},
                         user_id=1, amount=escrow.gross_kobo + escrow.fee_kobo)
    apply_pricing(tx, invoice, escrow)
    apply_pricing(tx, invoice, escrow)
    assert escrow.payout_kobo == (14405000 if store else 14245000)
    assert international_fees(tx.payment_metadata, escrow)["credit_kobo"] == (200000 if store else 40000)


@pytest.mark.parametrize("country,kind", [("NG", "domestic"), (None, "review"), ("GB", "review")])
def test_no_estimated_deductions(country, kind):
    assert verified_pricing({"channel": "card", "authorization": {"country_code": country}})["kind"] == kind

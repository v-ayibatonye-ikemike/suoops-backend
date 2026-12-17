from types import SimpleNamespace

import pytest

from app.services.international_pricing import apply_pricing, quote, reconcile_charge, verified_pricing
from app.services.merchant_settlements import international_fees


@pytest.mark.parametrize("amex", [True, False])
@pytest.mark.parametrize("target", [1, 15000000, 47840000, 47840001, 100000000000])
def test_quote(target, amex):
    result = quote(target, amex)
    assert result["net_kobo"] == target
    assert result["gross_kobo"] == target + result["platform_kobo"] + result["processor_kobo"]
    assert result["processor_kobo"] == 0
    assert result["gross_kobo"] == target + result["platform_kobo"]


def test_online_invoice_international_commission_is_not_stacked():
    invoice = SimpleNamespace(invoice_id="1", channel="web", online_fee_kobo=1500, platform_fee_kobo=1500)
    escrow = SimpleNamespace(gross_kobo=150000, seller_id=1, fee_kobo=0, delivery_fee_kobo=0)
    tx = SimpleNamespace(user_id=1, amount=150000, payment_metadata={
        "invoice_id": "1", "verified_pricing": {"kind": "international", "processor_kobo": 5000},
        "paystack_amounts": reconcile_charge(150000, 155000, {"requested_amount": 150000, "fees": 5000}),
    })
    for _ in range(2):
        apply_pricing(tx, invoice, escrow)
        assert escrow.payout_kobo == 148500
        assert tx.payment_metadata["international_fees"]["platform_kobo"] == 1500
    assert quote(145000, False)["gross_kobo"] == 150000


@pytest.mark.parametrize("store", [True, False])
@pytest.mark.parametrize("customer_paid", [True, False])
def test_single_fee_and_receipt(store, customer_paid):
    pricing = verified_pricing({"channel": "card", "authorization": {"country_code": "US"}, "fees": 595000})
    escrow = SimpleNamespace(gross_kobo=15000000, seller_id=1, fee_kobo=200000 if store else 0,
                             delivery_fee_kobo=0, charge_reference="INVPAY-1")
    invoice = SimpleNamespace(invoice_id="1", channel="storefront" if store else "manual", platform_fee_kobo=40000)
    tx = SimpleNamespace(payment_metadata={"verified_pricing": pricing, "invoice_id": "1"},
                         user_id=1, amount=escrow.gross_kobo + escrow.fee_kobo)
    extra = 595000 if customer_paid else 0
    tx.payment_metadata["paystack_amounts"] = reconcile_charge(
        tx.amount, tx.amount + extra, {"requested_amount": tx.amount, "fees": 595000},
    )
    apply_pricing(tx, invoice, escrow)
    apply_pricing(tx, invoice, escrow)
    assert escrow.payout_kobo == (14405000 if store else 14245000) + extra
    assert international_fees(tx.payment_metadata, escrow)["processor_kobo"] == 595000 - extra
    assert international_fees(tx.payment_metadata, escrow)["credit_kobo"] == (200000 if store else 40000)


@pytest.mark.parametrize("country,kind", [("NG", "domestic"), (None, "review"), ("GB", "review")])
def test_no_estimated_deductions(country, kind):
    assert verified_pricing({"channel": "card", "authorization": {"country_code": country}})["kind"] == kind


@pytest.mark.parametrize("paid,requested,fee", [
    (9999, 10000, 0), (10150, None, 150), (10150, 9999, 150), (10150, 10000, 151),
    (10150, 10000, 149), (10150, 10000, None), (10000, 10000, -1), (10001, 10000, True),
])
def test_unexplained_charge_never_unlocks_value(paid, requested, fee):
    assert reconcile_charge(10000, paid, {"requested_amount": requested, "fees": fee}) is None

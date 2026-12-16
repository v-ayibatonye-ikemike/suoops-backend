from unittest.mock import Mock

import pytest

from app.models.payment_models import PaymentTransaction
from app.services.escrow_service import refund_escrow
from tests import test_escrow_safety

order = test_escrow_safety.order


@pytest.mark.parametrize("amounts", [
    None,
    {"requested_kobo": 108000, "paid_kobo": 108000, "processor_kobo": None,
     "customer_fee_kobo": 0, "net_kobo": None},
    {"requested_kobo": 108000, "paid_kobo": 108000, "processor_kobo": 2000,
     "customer_fee_kobo": 0, "net_kobo": 106000},
    {"requested_kobo": 108000, "paid_kobo": 110000, "processor_kobo": 2000,
     "customer_fee_kobo": 2000, "net_kobo": 108000},
])
def test_paystack_refunds_checkout_principal_once(db_session, order, monkeypatch, amounts):
    order.delivery_fee_kobo = 5000
    metadata = {"collector": "paystack"}
    if amounts is not None:
        metadata["paystack_amounts"] = amounts
    transaction = PaymentTransaction(
        user_id=order.seller_id, reference=order.charge_reference, amount=108000,
        plan_before="free", plan_after="free", payment_metadata=metadata, customer_email="buyer@example.com",
    )
    db_session.add(transaction)
    db_session.commit()
    collector = Mock()
    collector.refund.return_value = {"data": {"id": 17}}
    factory = Mock(return_value=collector)
    monkeypatch.setattr("app.services.collections.get_collection_provider_named", factory)

    assert refund_escrow(db_session, order)
    assert refund_escrow(db_session, order)
    factory.assert_called_once_with("paystack")
    collector.refund.assert_called_once()
    assert collector.refund.call_args.kwargs["reference"] == transaction.reference
    # Goods + checkout service fee + delivery, never Paystack's surcharge.
    assert collector.refund.call_args.kwargs["amount_kobo"] == transaction.amount == 108000
    assert transaction.payment_metadata.get("paystack_amounts") == amounts

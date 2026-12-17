from decimal import Decimal

import pytest

from app.models import models
from app.services.invoice_service import build_invoice_service
from app.utils.feature_gate import platform_fee_kobo


@pytest.mark.parametrize(
    ("amount", "fee_kobo"),
    [
        ("1", 5000),
        ("10000", 5000),
        ("20000", 10000),
        ("58500", 29250),
        ("79999.99", 40000),
        ("100000", 40000),
        ("499999.99", 40000),
        ("500000", 40000),
        ("500000.01", 40000),
        ("999999.99", 40000),
        ("1000000", 50000),
        ("1000000.01", 50000),
        ("1140000", 50000),
        ("4999999.99", 50000),
        ("5000000", 100000),
        ("5000000.01", 100000),
        ("9999999.99", 100000),
        ("10000000", 200000),
        ("10000000.01", 200000),
        ("1000000000", 200000),
    ],
)
def test_manual_fee_inclusive_caps(amount, fee_kobo):
    assert platform_fee_kobo(Decimal(amount), channel="manual") == fee_kobo


@pytest.mark.parametrize(
    ("amount", "fee_kobo"),
    [("1000", 5000), ("1500", 5000), ("1667", 5001),
     ("500000", 200000), ("500000.01", 200000), ("999999.99", 200000),
     ("1000000", 400000), ("1000000.01", 600000), ("1500000", 600000), ("1500000.01", 800000)],
)
def test_storefront_fee_thresholds(amount, fee_kobo):
    assert platform_fee_kobo(Decimal(amount), channel="storefront") == fee_kobo


@pytest.mark.parametrize(
    ("amount", "fee_kobo"),
    [(1500, 5000), (500000, 40000), (1140000, 50000), (5000000, 100000), (10000000, 200000)],
)
def test_creation_records_and_deducts_capped_fee(db_session, amount, fee_kobo):
    user = models.User(name="Fee Caps", email="fee-caps@example.test", wallet_balance_kobo=200000)
    db_session.add(user)
    db_session.commit()
    invoice = build_invoice_service(db_session).create_invoice(
        user.id,
        {
            "invoice_type": "revenue",
            "amount": amount,
            "currency": "NGN",
            "customer_name": "Fee Customer",
            "lines": [{"description": "Order", "quantity": 1, "unit_price": amount}],
        },
    )
    assert invoice.platform_fee_kobo == fee_kobo
    assert user.wallet_balance_kobo == 200000 - fee_kobo

from decimal import Decimal

import pytest

from app.models import models
from app.services.invoice_service import build_invoice_service
from app.utils.feature_gate import legacy_manual_fee_kobo, platform_fee_kobo


@pytest.mark.parametrize(
    ("amount", "fee_kobo"),
    [
        ("1", 5000),
        ("5000", 5000),
        ("25002.49", 5000),
        ("25002.50", 5001),
        ("30002.50", 6001),
        ("58500", 11700),
        ("99997.49", 19999),
        ("99997.50", 20000),
        ("100000", 20000),
        ("500000", 20000),
        ("5000000", 20000),
        ("10000000", 20000),
        ("1000000000", 20000),
    ],
)
def test_manual_fee_flat_cap(amount, fee_kobo):
    assert platform_fee_kobo(Decimal(amount), channel="manual") == fee_kobo


def test_historical_fee_estimates_keep_the_previous_schedule():
    assert legacy_manual_fee_kobo(5000) == 5000
    assert legacy_manual_fee_kobo(999999.99) == 40000
    assert legacy_manual_fee_kobo(1000000) == 50000
    assert legacy_manual_fee_kobo(10000000) == 200000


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
    [(5000, 5000), (58500, 11700), (100000, 20000), (1140000, 20000)],
)
def test_creation_records_fee_and_accepts_exact_wallet_balance(db_session, amount, fee_kobo):
    user = models.User(name="Fee Caps", email="fee-caps@example.test", wallet_balance_kobo=fee_kobo)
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
    assert user.wallet_balance_kobo == 0

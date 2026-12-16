"""Wallet top-up endpoint (/invoices/purchase-pack) — the wallet-credit contract.

Regression guard: this endpoint previously imported a removed constant
(PACK_OPTIONS) and 500'd on every call. It now takes an amount tier and records
wallet_credit_kobo so the Paystack webhook credits the prepaid wallet.
"""

import secrets
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.models.payment_models import PaymentStatus, PaymentTransaction
from app.services.otp_service import _SHARED_STORE, OTPRecord


def _auth_headers(client: TestClient) -> dict[str, str]:
    phone = "+234" + secrets.token_hex(4)
    start = client.post(
        "/auth/signup/request",
        json={
            "phone": phone,
            "email": f"{phone.lstrip('+')}@example.com",
            "name": "TUser",
            "business_name": "TUser Biz",
            "accept_terms": True,
        },
    )
    assert start.status_code == 200, start.text
    raw = _SHARED_STORE.get(f"otp:signup:{phone}")  # type: ignore[attr-defined]
    otp = OTPRecord.deserialize(raw).code
    verify = client.post(
        "/auth/signup/verify",
        json={
            "phone": phone,
            "otp": otp,
            "bank_name": "Test Bank",
            "account_number": "0123456789",
            "account_name": "TUser Biz",
        },
    )
    assert verify.status_code == 200, verify.text
    return {"Authorization": f"Bearer {verify.json()['access_token']}"}


@pytest.mark.parametrize("tier", [1250, 5000, 20000])
def test_wallet_topup_initializes_and_records_wallet_credit(db_session, tier):
    client = TestClient(app)
    headers = _auth_headers(client)

    mock_response = Mock()
    mock_response.raise_for_status = Mock()
    mock_response.json.return_value = {
        "status": True,
        "data": {"authorization_url": "https://paystack.test/pay/topup"},
    }
    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(return_value=mock_response)
        r = client.post("/invoices/purchase-pack", params={"amount": tier}, headers=headers)
        assert mock_client.return_value.__aenter__.return_value.post.await_args.kwargs["json"]["amount"] == tier * 100

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["authorization_url"] == "https://paystack.test/pay/topup"
    assert body["reference"].startswith("INVPACK-")
    assert body["wallet_credit_naira"] == body["amount"] == tier

    tx = db_session.query(PaymentTransaction).filter(PaymentTransaction.reference == body["reference"]).one()
    assert tx.payment_metadata["wallet_credit_kobo"] == tx.amount == tier * 100

    from app.api.routes_webhooks import _handle_paystack_invoice_pack
    from app.models.models import User

    user = db_session.get(User, tx.user_id)
    balance = user.wallet_balance_kobo or 0
    event = {"event": "charge.success", "data": {"reference": tx.reference}}
    with patch("app.services.collections.get_collection_provider_named") as provider:
        status = provider.return_value.verify_charge.return_value
        status.status = "successful"
        status.currency = "NGN"
        status.amount_kobo = tx.amount + 1904
        status.raw = {"data": {"reference": tx.reference, "requested_amount": tx.amount, "fees": 1903}}
        assert _handle_paystack_invoice_pack(event, db_session, None)["status"] == "error"
        assert user.wallet_balance_kobo == balance
        status.raw["data"]["fees"] = 1904
        _handle_paystack_invoice_pack(event, db_session, None)
        assert _handle_paystack_invoice_pack(event, db_session, None)["status"] == "duplicate"
    assert user.wallet_balance_kobo == balance + tier * 100
    assert tx.payment_metadata["paystack_amounts"]["customer_fee_kobo"] == 1904


@pytest.mark.asyncio
async def test_paystack_link_requests_principal_to_kobo():
    from app.services.payment_providers import PaymentRouter

    with patch("app.services.payment_providers.paystack_async_client") as client:
        post = client.return_value.__aenter__.return_value.post
        post.return_value = Mock()
        post.return_value.json.return_value = {"data": {"authorization_url": "https://paystack.test/pay"}}
        await PaymentRouter("test").create_payment_link("test", Decimal("5000.27"), "test@example.com")
        assert post.await_args.kwargs["json"]["amount"] == 500027


def test_wallet_topup_rejects_non_tier_amount():
    client = TestClient(app)
    headers = _auth_headers(client)
    r = client.post("/invoices/purchase-pack", params={"amount": 999}, headers=headers)
    assert r.status_code == 400


@pytest.mark.parametrize("status", list(PaymentStatus))
def test_wallet_topup_status_reports_persisted_status(db_session, status):
    client = TestClient(app)
    headers = _auth_headers(client)
    response = Mock()
    response.json.return_value = {
        "status": True,
        "data": {"authorization_url": "https://checkout.paystack.com/test"},
    }
    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
        initialized = client.post("/invoices/purchase-pack", headers=headers)
    assert initialized.status_code == 200
    reference = initialized.json()["reference"]
    transaction = db_session.query(PaymentTransaction).filter_by(reference=reference).one()
    transaction.status = status
    db_session.commit()

    result = client.get(f"/invoices/purchase-pack/{reference}/status", headers=headers)
    assert result.status_code == 200, result.text
    assert result.json() == {"reference": reference, "status": status.value}
    assert db_session.query(PaymentTransaction).filter_by(reference=reference).one().status == status


def test_wallet_topup_status_requires_authentication():
    result = TestClient(app).get("/invoices/purchase-pack/INVPACK-private/status")
    assert result.status_code == 401


def test_wallet_topup_status_does_not_expose_another_users_payment(db_session):
    client = TestClient(app)
    owner_headers = _auth_headers(client)
    response = Mock()
    response.json.return_value = {
        "status": True,
        "data": {"authorization_url": "https://checkout.paystack.com/test"},
    }
    with patch("httpx.AsyncClient") as mock_client:
        mock_client.return_value.__aenter__.return_value.post = AsyncMock(return_value=response)
        initialized = client.post("/invoices/purchase-pack", headers=owner_headers)
    reference = initialized.json()["reference"]
    stranger_headers = _auth_headers(client)
    result = client.get(f"/invoices/purchase-pack/{reference}/status", headers=stranger_headers)
    assert result.status_code == 404

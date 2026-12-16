import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException, Response
from pydantic import SecretStr
from test_invoice_payment_service import _seed

from app.api.routes_invoice_public import _initialize_crypto, _public_invoice_payload
from app.models.models import BitnobLiveDeposit, StorefrontOrderEscrow
from app.services import bitnob_checkout as checkout
from app.services import bitnob_live as live
from app.services import escrow_service, invoice_payment_service, merchant_payment_policy


@pytest.fixture
def sale(db_session, monkeypatch):
    issuer, invoice = _seed(db_session)
    for name, value in {
        "ENV": "prod", "ESCROW_ENABLED": True, "BITNOB_LIVE_CHECKOUT_ENABLED": True,
        "BITNOB_LIVE_COMPANY_ID": "company", "BITNOB_LIVE_CLIENT_ID": "fixture",
        "BITNOB_LIVE_CLIENT_SECRET": SecretStr("client-secret"),
        "BITNOB_LIVE_WEBHOOK_SECRET": SecretStr("webhook-secret"),
        "BITNOB_BTC_CHECKOUT_ENABLED": True, "BITNOB_USDC_CHECKOUT_ENABLED": True,
    }.items():
        monkeypatch.setattr(checkout.settings, name, value)
    monkeypatch.setattr(merchant_payment_policy, "merchant_verified", lambda _: True)
    monkeypatch.setattr(invoice_payment_service, "merchant_uses_platform_balance", lambda _: True)
    monkeypatch.setattr(checkout, "available", lambda _: True)
    return issuer, invoice


@pytest.mark.parametrize("amount,allowed", [
    ("499", False), ("500", True), ("500.25", False), ("10000000", True), ("10000001", False),
])
def test_public_coin_total(sale, db_session, amount, allowed):
    issuer, invoice = sale
    invoice.amount = Decimal(amount)
    assert bool(_public_invoice_payload(invoice, issuer, db_session)["crypto_assets"]) is allowed


def test_small_token_estimate_does_not_lock_invoice(sale, db_session, monkeypatch):
    issuer, invoice = sale
    invoice.amount = Decimal("500")
    db_session.commit()
    monkeypatch.setattr(checkout, "fetch_deposit_rate", lambda *_: Decimal("1500"))
    with pytest.raises(HTTPException) as error:
        _initialize_crypto(Response(), invoice.invoice_id, db_session, "USDC")
    assert error.value.status_code == 422
    db_session.refresh(invoice)
    assert invoice.bitnob_checkout_reference is None


@pytest.mark.parametrize("asset", ["ETH", "SOL", "BTC", "USDC"])
def test_unavailable_does_not_reserve(sale, db_session, monkeypatch, asset):
    issuer, invoice = sale
    monkeypatch.setattr(checkout.settings, "BITNOB_BTC_CHECKOUT_ENABLED", False)
    monkeypatch.setattr(checkout.settings, "BITNOB_USDC_CHECKOUT_ENABLED", False)
    assert _public_invoice_payload(invoice, issuer)["crypto_assets"] == ["USDT"]
    with pytest.raises(HTTPException):
        _initialize_crypto(Response(), invoice.invoice_id, db_session, asset)
    assert invoice.bitnob_checkout_reference is None


@pytest.mark.parametrize("asset,chain,address,price,scale", [
    ("BTC", "bitcoin", "1BoatSLRHtKNngkdXEeobR76b53LETtpyT", "0.00000001", 8),
    ("USDC", "ethereum", "0x" + "a" * 40, "0.00065", 6),
])
@pytest.mark.parametrize("short", [False, True])
def test_reserved_coin(sale, db_session, monkeypatch, asset, chain, address, price, scale, short):
    issuer, invoice = sale
    assert _public_invoice_payload(invoice, issuer)["crypto_assets"] == ["USDT", "BTC", "USDC"]
    exchange = {}

    def provider(request):
        path = request.url.path
        if path == "/api/whoami":
            return httpx.Response(200, json={"data": {"environment": "live"}})
        if path == "/api/exchange-rates":
            assert request.method == "GET" and request.url.query == f"from={asset}&to=NGN".encode()
            return httpx.Response(200, json={"data": {
                "base_currency": asset, "target_currency": "NGN",
                "sell_rate": "100000000" if asset == "BTC" else "1500",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }})
        if path == "/api/exchange-rates/conversions/order":
            return httpx.Response(200, json={"data": {
                "id": "order", "status": "completed", "company_id": "company",
                "from_currency": asset, "from_amount": exchange["send_quantity"],
                "to_currency": "NGN", "to_amount": exchange["receive_quantity"],
            }})
        terms = json.loads(request.content)
        if path == "/api/addresses":
            assert terms["chain"] == chain
            return httpx.Response(200, json={"data": {
                **terms, "address": address, "company_id": "company", "status": "active",
            }})
        assert (terms["base_currency"], terms["quote_currency"], terms["side"]) == ("NGN", asset, "BUY")
        if path == "/api/trading/quotes":
            exchange.update(send_currency=asset, receive_currency="NGN", receive_quantity=terms["quantity"],
                            send_quantity=format(Decimal(price) * Decimal(terms["quantity"]), "f"))
            return httpx.Response(200, json={"data": {"quote": {
                **terms, "id": "quote", "price": price, "exchange": exchange,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
            }}})
        assert path == "/api/trading/orders" and not short
        return httpx.Response(200, json={"data": {"order": {
            **terms, "id": "order", "status": "filled", "filled_quantity": terms["quantity"],
            "remaining_quantity": "0",
        }}})

    for method in ("fetch_deposit_rate", "fetch_crypto_quote", "create_crypto_address",
                   "execute_conversion", "verify_conversion_credit"):
        monkeypatch.setattr(checkout, method, partial(getattr(live, method), transport=httpx.MockTransport(provider)))
    status = _initialize_crypto(Response(), invoice.invoice_id, db_session, asset)
    assert status["address"] == address and status["chain"] == chain and status["asset"] == asset
    assert not exchange
    units = int((Decimal(status["amount_kobo"]) / 100 * Decimal(price)).scaleb(scale))
    assert status["estimated_units"] == (11_000 if asset == "BTC" else 7_333_334)
    assert _initialize_crypto(Response(), invoice.invoice_id, db_session, asset) == status
    assert not exchange
    assert _public_invoice_payload(invoice, issuer)["crypto_assets"] == [asset]
    with pytest.raises(invoice_payment_service.PaymentInitError):
        checkout.prepare_checkout(db_session, invoice, issuer, asset="USDT")

    def notify(token, network):
        raw = json.dumps({"event": "deposit.success", "event_id": event_id, "data": {
            "transaction_id": transaction_id, "chain": network, "currency": token, "fee": "0",
            "address": address, "hash": ("0x" if asset == "USDC" else "") + "b" * 64,
            "amount": str(units - 1 if short else units + 1),
        }}).encode()
        signature = hmac.new(b"webhook-secret", raw, hashlib.sha512).hexdigest()
        return checkout.record_confirmed_deposit(db_session, raw, signature)

    event_id, transaction_id = str(uuid4()), str(uuid4())
    with pytest.raises(live.BitnobLiveError):
        notify(asset, "solana")
    if asset == "USDC":
        with pytest.raises(invoice_payment_service.PaymentInitError):
            notify("USDT", chain)
    assert notify(asset, chain) == notify(asset, chain) == "deposit_received"
    assert db_session.query(BitnobLiveDeposit).count() == 1
    if short:
        assert checkout.assess_deposit(db_session, invoice.id) == "deposit_review"
        assert invoice.status == "pending"
        return
    assert checkout.assess_deposit(db_session, invoice.id) == "conversion_review"
    assert checkout.convert_reviewed_deposit(db_session, invoice.id, issuer.id) == "ngn_settlement_review"
    row = db_session.get(checkout.BitnobLiveCheckout, invoice.id)
    assert row.conversion["asset"] == asset and row.conversion["surplus_units"] == 1
    escrow = db_session.query(StorefrontOrderEscrow).filter_by(invoice_id=invoice.id).one()
    assert invoice.status == "paid" and escrow.status == "held" and escrow_service._is_bitnob_hold(escrow)

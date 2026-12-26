import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import BaseAppSettings
from app.services.bitnob_live import (
    BitnobLiveError,
    UsdtQuote,
    create_ethereum_address,
    execute_conversion,
    fetch_usdt_quote,
    parse_confirmed_deposit,
    verify_conversion_credit,
    verify_live_access,
)


def test_signed_dashboard_ping_is_not_a_deposit(client, db_session, monkeypatch):
    from app.core.config import settings
    from app.models.models import BitnobLiveDeposit

    monkeypatch.setattr(settings, "ENV", "prod")
    monkeypatch.setattr(settings, "BITNOB_LIVE_CHECKOUT_ENABLED", False)
    monkeypatch.setattr(settings, "BITNOB_LIVE_WEBHOOK_SECRET", SecretStr("test-only"))
    ping = {
        "message": "This is a test event from Bitnob to verify your webhook endpoint.",
        "test": True,
        "webhook_id": "12345678-1234-4123-a123-123456789abc",
    }

    def send(payload, key=b"test-only"):
        body = json.dumps(payload, indent=2).encode()
        signature = hmac.new(key, body, hashlib.sha512).hexdigest()
        return client.post("/webhooks/bitnob", content=body, headers={"x-bitnob-signature": signature})

    assert send(ping, b"wrong").status_code == 400
    assert client.post("/webhooks/bitnob", json=ping).status_code == 400
    for change in ({"test": 1}, {"message": "other"}, {"webhook_id": "bad"}, {"event": "deposit.success"}):
        assert send({**ping, **change}).status_code == 400
    envelope = {"event": "webhook.test", "event_id": "evt_test_1", "data": ping}
    assert send(envelope, b"wrong").status_code == 400
    assert send({**envelope, "event": "deposit.success"}).status_code == 400
    assert send({**envelope, "data": {**ping, "test": False}}).status_code == 400
    assert send({**envelope, "data": None}).status_code == 400
    for payload in (ping, envelope):
        for _ in range(2):
            result = send(payload)
            assert result.status_code == 200
            assert result.json() == {"status": "test"}
    assert db_session.query(BitnobLiveDeposit).count() == 0


def _config(**overrides: str | bool | SecretStr) -> BaseAppSettings:
    config = BaseAppSettings(_env_file=None)
    return config.model_copy(update={
        "ENV": "prod",
        "BITNOB_LIVE_CHECKOUT_ENABLED": True,
        "BITNOB_LIVE_CLIENT_ID": "fixture",
        "BITNOB_LIVE_CLIENT_SECRET": SecretStr("fixture-secret"),
        **overrides,
    })


@pytest.mark.parametrize("override", [
    {"BITNOB_LIVE_CHECKOUT_ENABLED": False},
    {"ENV": "test"},
    {"BITNOB_LIVE_CLIENT_ID": ""},
])
def test_invalid_configuration_never_calls_bitnob(override: dict[str, str | bool]) -> None:
    def unexpected(_: httpx.Request) -> httpx.Response:
        pytest.fail("No network call expected")

    with pytest.raises(BitnobLiveError):
        verify_live_access(_config(**override), transport=httpx.MockTransport(unexpected))


@pytest.mark.parametrize("change", [
    {"sell_rate": "0"}, {"sell_rate": "NaN"}, {"target_currency": "USD"}, {"base_currency": "USDT"},
    {"timestamp": "2020-01-01T00:00:00Z"}, {"timestamp": None}, {"timestamp": "invalid"},
])
def test_deposit_rate_rejects_invalid_data(change):
    from app.services.bitnob_live import fetch_deposit_rate

    def handle(request):
        if request.url.path == "/api/whoami":
            return httpx.Response(200, json={"data": {"environment": "live"}})
        return httpx.Response(200, json={"data": {
            "base_currency": "BTC", "target_currency": "NGN", "sell_rate": "67886370.00572920",
            "timestamp": datetime.now(timezone.utc).isoformat(), **change,
        }})

    with pytest.raises(BitnobLiveError):
        fetch_deposit_rate(_config(), "BTC", transport=httpx.MockTransport(handle))


def test_authentication_verifies_exact_live_environment() -> None:
    def whoami(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and str(request.url) == "https://api.bitnob.com/api/whoami"
        assert request.content == b""
        request_data = ":".join([
            request.headers["x-auth-client"], request.headers["x-auth-timestamp"], request.headers["x-auth-nonce"], "",
        ])
        assert request.headers["x-auth-signature"] == hmac.new(
            b"fixture-secret", request_data.encode(), hashlib.sha256,
        ).hexdigest()
        return httpx.Response(200, json={"data": {"environment": "live"}})

    verify_live_access(_config(), transport=httpx.MockTransport(whoami))


@pytest.mark.parametrize(("response", "error"), [
    (httpx.Response(200, json={"data": {"environment": "sandbox"}}), "did not confirm"),
    (httpx.Response(200, json={"success": False, "data": {"environment": "live"}}), "unconfirmed"),
    (httpx.Response(302, headers={"location": "https://example.com"}), "HTTP 302"),
    (httpx.Response(403, headers={"x-correlation-id": "req_1234"}), r"HTTP 403 \(req_1234\)"),
])
def test_unconfirmed_environment_fails_closed(response: httpx.Response, error: str) -> None:
    calls = 0

    def whoami(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return response

    with pytest.raises(BitnobLiveError, match=error):
        verify_live_access(_config(), transport=httpx.MockTransport(whoami))
    assert calls == 1


def test_quote_signs_exact_body_and_rejects_shortfall_or_expiry() -> None:
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(seconds=10)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/whoami":
            return httpx.Response(200, json={"data": {"environment": "live"}})
        assert request.method == "POST" and request.url.path == "/api/trading/quotes"
        signed = ":".join([
            request.headers["x-auth-client"], request.headers["x-auth-timestamp"], request.headers["x-auth-nonce"],
            request.content.decode(),
        ])
        assert request.headers["x-auth-signature"] == hmac.new(
            b"fixture-secret", signed.encode(), hashlib.sha256,
        ).hexdigest()
        terms = json.loads(request.content)
        assert terms == {"base_currency": "NGN", "quote_currency": "USDT", "side": "BUY", "quantity": "2000"}
        return httpx.Response(200, json={"data": {"quote": {
            **terms, "id": "test-quote", "price": "0.0006600001", "expires_at": expiry.isoformat(),
        }}})

    quote = fetch_usdt_quote(_config(), 200_000, transport=httpx.MockTransport(handle))
    assert quote.required_units == 1_320_001
    assert not quote.covers_deposit(1_320_000, now)
    assert quote.covers_deposit(1_320_001, now)
    assert not quote.covers_deposit(1_320_001, expiry)


@pytest.mark.parametrize("environment,company,expected_calls", [
    ("sandbox", "merchant", 1),
    ("live", "other-merchant", 2),
    ("live", "merchant", 2),
])
def test_address_is_created_only_in_live_and_must_match_company(environment, company, expected_calls) -> None:
    reference = "SUOOPS-USDT-" + "0" * 32
    address = "0x" + "A" * 40
    paths = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/api/whoami":
            return httpx.Response(200, json={"data": {"environment": environment}})
        assert request.url.path == "/api/addresses" and request.method == "POST"
        assert json.loads(request.content) == {"chain": "ethereum", "reference": reference}
        return httpx.Response(200, json={"data": {
            "chain": "ethereum", "reference": reference, "status": "active", "address": address, "company_id": company,
        }})

    config = _config(BITNOB_LIVE_COMPANY_ID="merchant")
    if environment == "live" and company == "merchant":
        assert create_ethereum_address(config, reference, transport=httpx.MockTransport(handle)) == address.lower()
    else:
        with pytest.raises(BitnobLiveError):
            create_ethereum_address(config, reference, transport=httpx.MockTransport(handle))
    assert paths == ["/api/whoami", "/api/addresses"][:expected_calls]


@pytest.mark.parametrize("chain,signature_valid", [
    ("ethereum", True),
    ("tron", True),
    ("ethereum", False),
])
def test_confirmed_deposit_requires_matching_signature_and_network(chain: str, signature_valid: bool) -> None:
    event_id = "944a4089-6065-49ca-8f43-fb10f15c59e6"
    transaction_id = "3ac20197-f0c7-4553-ac32-9ead17c7f0a9"
    raw = json.dumps({
        "event": "deposit.success",
        "event_id": event_id,
        "data": {
            "chain": chain, "currency": "USDT", "fee": "0", "amount": "1320001",
            "address": "0x" + "A" * 40, "hash": "0x" + "B" * 64, "transaction_id": transaction_id,
        },
    }).encode()
    signature = hmac.new(b"webhook-secret", raw if signature_valid else raw + b" ", hashlib.sha512).hexdigest()
    config = _config(BITNOB_LIVE_WEBHOOK_SECRET=SecretStr("webhook-secret"))
    if not signature_valid or chain != "ethereum":
        with pytest.raises(BitnobLiveError, match="signature mismatch|Unexpected Bitnob deposit details"):
            parse_confirmed_deposit(config, raw, signature)
    else:
        deposit = parse_confirmed_deposit(config, raw, signature)
        assert deposit is not None
        assert str(deposit.event_id) == event_id
        assert str(deposit.transaction_id) == transaction_id
        assert deposit.address == "0x" + "a" * 40
        assert deposit.tx_hash == "0x" + "b" * 64
        assert deposit.units == 1_320_001


@pytest.mark.parametrize("credited", ["2000", "1999"])
def test_conversion_requires_exact_company_credit(credited: str) -> None:
    config = _config(BITNOB_LIVE_COMPANY_ID="fixture-company")
    quote = UsdtQuote("quote", 200_000, 1_320_000, datetime.now(timezone.utc) + timedelta(seconds=10), "0.00066")
    reference = "trade-SUOOPS-USDT-" + "0" * 32

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/whoami":
            return httpx.Response(200, json={"data": {"environment": "live"}})
        if request.url.path == "/api/trading/orders":
            terms = json.loads(request.content)
            assert terms["quote_id"] == quote.id and terms["reference"] == reference
            return httpx.Response(200, json={"data": {"order": {
                **terms, "id": "order", "status": "filled", "filled_quantity": "2000", "remaining_quantity": "0",
            }}})
        assert request.url.path == "/api/exchange-rates/conversions/order" and request.method == "GET"
        return httpx.Response(200, json={"data": {
            "id": "order", "company_id": "fixture-company", "status": "completed", "from_currency": "USDT",
            "to_currency": "NGN", "from_amount": "1.32", "to_amount": credited,
        }})

    transport = httpx.MockTransport(handle)
    order_id = execute_conversion(config, reference, quote, transport=transport)
    if credited == "2000":
        verify_conversion_credit(config, order_id, quote, transport=transport)
    else:
        with pytest.raises(BitnobLiveError, match="expected NGN credit"):
            verify_conversion_credit(config, order_id, quote, transport=transport)

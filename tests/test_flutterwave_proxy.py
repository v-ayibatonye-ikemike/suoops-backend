"""Every Flutterwave operation uses the shared, allowlisted payment egress."""

from __future__ import annotations

import httpx
import pytest

from app.core.config import settings
from app.services.collections.flutterwave import FlutterwaveCollectionProvider
from app.services.payouts.flutterwave import FlutterwavePayoutProvider


class _FakeClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        _CAPTURED.append(kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, **kwargs):
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"status": "successful", "amount": 500, "currency": "NGN", "id": 123},
            },
        )

    def post(self, url, **kwargs):
        return httpx.Response(200, json={"status": "success", "data": {"link": "https://checkout.example.test"}})


_CAPTURED: list[dict] = []


@pytest.fixture(autouse=True)
def isolate_proxy_settings(monkeypatch):
    _CAPTURED.clear()
    monkeypatch.setattr(settings, "PAYSTACK_PROXY", None)
    monkeypatch.setattr(settings, "FLUTTERWAVE_TRANSFER_PROXY", None)
    monkeypatch.setattr(settings, "FLUTTERWAVE_SECRET", "FLWSECK_fixture_not_a_secret")
    monkeypatch.setattr(httpx, "Client", _FakeClient)


def test_proxy_used_when_configured(monkeypatch):
    _CAPTURED.clear()
    monkeypatch.setattr(httpx, "Client", _FakeClient)
    monkeypatch.setattr(settings, "FLUTTERWAVE_TRANSFER_PROXY", "http://10.0.0.1:3128")

    prov = FlutterwavePayoutProvider()
    with prov._http_client(15):
        pass

    assert _CAPTURED[-1].get("proxy") == "http://10.0.0.1:3128"


def test_no_proxy_when_unset(monkeypatch):
    _CAPTURED.clear()
    monkeypatch.setattr(httpx, "Client", _FakeClient)
    monkeypatch.setattr(settings, "FLUTTERWAVE_TRANSFER_PROXY", None)

    prov = FlutterwavePayoutProvider()
    with prov._http_client(20):
        pass

    assert "proxy" not in _CAPTURED[-1]
    assert _CAPTURED[-1].get("timeout") == 20


def test_paystack_proxy_takes_precedence_over_stale_flutterwave_proxy(monkeypatch):
    monkeypatch.setattr(settings, "PAYSTACK_PROXY", "http://shared-proxy.example.test:3128")
    monkeypatch.setattr(settings, "FLUTTERWAVE_TRANSFER_PROXY", "http://old-proxy.example.test:3128")
    with FlutterwavePayoutProvider()._http_client(15):
        pass
    assert _CAPTURED[-1]["proxy"] == "http://shared-proxy.example.test:3128"


@pytest.mark.parametrize("operation", ["initialize", "verify", "refund"])
@pytest.mark.parametrize("proxy_setting", ["PAYSTACK_PROXY", "FLUTTERWAVE_TRANSFER_PROXY"])
def test_all_collection_operations_use_configured_proxy(monkeypatch, operation, proxy_setting):
    monkeypatch.setattr(settings, proxy_setting, "http://shared-proxy.example.test:3128")
    provider = FlutterwaveCollectionProvider()
    if operation == "initialize":
        provider.initialize_hold_charge(
            amount_kobo=50000,
            reference="INVPAY-fixture",
            customer_email="buyer@example.test",
            customer_phone=None,
            customer_name=None,
            callback_url="https://example.test/return",
            narration="Fixture",
            metadata={},
        )
    elif operation == "verify":
        assert provider.verify_charge("INVPAY-fixture").status == "successful"
    else:
        provider.refund(reference="INVPAY-fixture", amount_kobo=50000, note="Fixture")
    assert _CAPTURED
    assert all(call.get("proxy") == "http://shared-proxy.example.test:3128" for call in _CAPTURED)


@pytest.mark.parametrize("operation", ["initialize", "verify", "refund", "payout_client"])
def test_proxy_failure_does_not_retry_direct(monkeypatch, operation):
    from app.services.collections.base import CollectionError

    calls = []
    monkeypatch.setattr(settings, "PAYSTACK_PROXY", "http://shared-proxy.example.test:3128")

    def fail(**kwargs):
        calls.append(kwargs)
        raise httpx.ProxyError("Fixture proxy unavailable")

    monkeypatch.setattr(httpx, "Client", fail)
    provider = FlutterwaveCollectionProvider()
    if operation == "verify":
        assert provider.verify_charge("INVPAY-fixture").status == "unknown"
    elif operation == "payout_client":
        with pytest.raises(httpx.ProxyError):
            FlutterwavePayoutProvider()._http_client(15)
    elif operation == "refund":
        with pytest.raises(CollectionError):
            provider.refund(reference="INVPAY-fixture", amount_kobo=50000, note="Fixture")
    else:
        with pytest.raises(CollectionError):
            provider.initialize_hold_charge(
                amount_kobo=50000,
                reference="INVPAY-fixture",
                customer_email="buyer@example.test",
                customer_phone=None,
                customer_name=None,
                callback_url="https://example.test/return",
                narration="Fixture",
                metadata={},
            )
    assert len(calls) == 1
    assert calls[0]["proxy"] == "http://shared-proxy.example.test:3128"

from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.routes_auth import get_current_user_id
from app.api.routes_sourcing import router
from app.core.config import settings
from app.models.sourcing_schemas import DetailIn, SearchIn
from app.services import hiobuy


def product(*, variants=False):
    data = {
        "id": "123456",
        "channel": "1688",
        "title": {"original": "Notebook", "translated": "Notebook"},
        "price": {"display_amount": 12.5},
        "description": {"translated": "<script>untrusted()</script>"},
    }
    if variants:
        data["variants"] = [{
            "sku_id": "sku-red",
            "price": {"display_amount": 12.5},
            "stock": 0,
            "attributes": [{"name": "Color", "value": "Red"}],
        }]
    return data


def search_body():
    return {
        "channel": "1688", "page": 1, "page_size": 12, "total": 1,
        "items": [product()], "request_id": "req_test",
    }


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.setattr(settings, "HIOBUY_ENABLED", True)
    monkeypatch.setattr(settings, "HIOBUY_API_KEY", SecretStr("hio_live_fake_for_unit_tests"))
    monkeypatch.setattr(settings, "HIOBUY_PILOT_USER_IDS", [42])
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user_id] = lambda: 42
    with TestClient(app) as client:
        yield client


def transport(monkeypatch, handler):
    monkeypatch.setattr(
        hiobuy, "_client",
        lambda: httpx.Client(base_url="https://api.hiobuy.com", transport=httpx.MockTransport(handler)),
    )


def test_search_sends_only_product_request_and_strips_untrusted_fields(pilot, monkeypatch):
    def respond(request):
        import json

        assert request.url == "https://api.hiobuy.com/v1/products/search"
        assert json.loads(request.content) == {
            "channel": "1688", "keyword": "notebooks", "page": 1, "page_size": 12,
            "language": "en", "response_format": "standard",
        }
        return httpx.Response(200, json=search_body())

    transport(monkeypatch, respond)
    response = pilot.post("/sourcing/products/search", json={"channel": "1688", "keyword": "  notebooks  "})
    assert response.status_code == 200
    assert response.json()["items"][0]["price"]["display_amount"] == 12.5
    assert "description" not in response.json()["items"][0]


def test_detail_preserves_zero_stock_and_unknown_price(pilot, monkeypatch):
    data = product(variants=True)
    data["price"] = {}
    transport(monkeypatch, lambda request: httpx.Response(200, json={"product": data}))
    response = pilot.post("/sourcing/products/detail", json={"channel": "1688", "id": "123456"})
    assert response.status_code == 200
    assert response.json()["product"]["variants"][0]["stock"] == 0
    assert response.json()["product"]["price"]["display_amount"] is None


@pytest.mark.parametrize("enabled,users", [(False, [42]), (True, []), (True, [99])])
def test_pilot_gate_prevents_provider_calls(pilot, monkeypatch, enabled, users):
    monkeypatch.setattr(settings, "HIOBUY_ENABLED", enabled)
    monkeypatch.setattr(settings, "HIOBUY_PILOT_USER_IDS", users)
    client_factory = Mock()
    monkeypatch.setattr(hiobuy, "_client", client_factory)
    assert pilot.get("/sourcing/status").json()["available"] is False
    response = pilot.post("/sourcing/products/search", json={"channel": "1688", "keyword": "notebooks"})
    assert response.status_code == 403
    client_factory.assert_not_called()


@pytest.mark.parametrize("key", [None, SecretStr("hio_test_not_live"), SecretStr("")])
def test_missing_or_sandbox_key_never_calls_provider(pilot, monkeypatch, key):
    monkeypatch.setattr(settings, "HIOBUY_API_KEY", key)
    client_factory = Mock()
    monkeypatch.setattr(hiobuy, "_client", client_factory)
    assert pilot.get("/sourcing/status").json()["available"] is False
    response = pilot.post("/sourcing/products/search", json={"channel": "1688", "keyword": "notebooks"})
    assert response.status_code == 503
    client_factory.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        {"channel": "other", "keyword": "notebooks"},
        {"channel": "1688", "keyword": " "},
        {"channel": "1688", "keyword": "x" * 101},
        {"channel": "1688", "keyword": "notebooks", "page_size": 21},
        {"channel": "1688", "keyword": "notebooks", "page": 21},
        {"channel": "1688", "keyword": "notebooks", "url": "https://example.test"},
    ],
)
def test_invalid_search_is_rejected_before_provider(pilot, monkeypatch, body):
    client_factory = Mock()
    monkeypatch.setattr(hiobuy, "_client", client_factory)
    assert pilot.post("/sourcing/products/search", json=body).status_code == 422
    client_factory.assert_not_called()


@pytest.mark.parametrize(
    "status,expected",
    [(401, 503), (403, 503), (404, 404), (422, 422), (429, 429), (500, 502), (302, 502)],
)
def test_upstream_errors_are_explicit_and_do_not_leak_provider_body(pilot, monkeypatch, status, expected):
    transport(monkeypatch, lambda request: httpx.Response(
        status, json={"error": {"message": "sensitive-provider-message"}}, headers={"Retry-After": "60"},
    ))
    response = pilot.post("/sourcing/products/search", json={"channel": "1688", "keyword": "notebooks"})
    assert response.status_code == expected
    assert "sensitive-provider-message" not in response.text
    if status == 429:
        assert response.headers["Retry-After"] == "60"


@pytest.mark.parametrize("body", [{}, {"items": []}, {"error": {"code": "CHANNEL_NOT_AUTHORIZED"}}])
def test_success_status_with_invalid_body_is_not_an_empty_success(pilot, monkeypatch, body):
    transport(monkeypatch, lambda request: httpx.Response(200, json=body))
    response = pilot.post("/sourcing/products/search", json={"channel": "1688", "keyword": "notebooks"})
    assert response.status_code == 502


@pytest.mark.parametrize("failure,expected", [(httpx.ReadTimeout, 504), (httpx.ConnectError, 502)])
def test_transport_errors_do_not_retry(pilot, monkeypatch, failure, expected):
    calls = []

    def respond(request):
        calls.append(request)
        raise failure("provider unavailable", request=request)

    transport(monkeypatch, respond)
    response = pilot.post("/sourcing/products/search", json={"channel": "1688", "keyword": "notebooks"})
    assert response.status_code == expected
    assert len(calls) == 1


def test_authentication_is_required():
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.get("/sourcing/status").status_code == 401


def test_only_read_only_product_endpoints_exist(pilot):
    for path in ("orders/create", "orders/pay", "inventory/import", "shipments"):
        assert pilot.post(f"/sourcing/{path}", json={}).status_code == 404


def test_service_refuses_non_product_paths():
    with pytest.raises(ValueError, match="Only product"):
        hiobuy._post("/v1/orders/pay", {}, hiobuy.SearchOut)


def test_all_documented_channels_are_accepted():
    for channel in ("1688", "taobao", "weidian"):
        assert SearchIn(channel=channel, keyword="notebooks").channel == channel
        assert DetailIn(channel=channel, id="current-product-id").channel == channel

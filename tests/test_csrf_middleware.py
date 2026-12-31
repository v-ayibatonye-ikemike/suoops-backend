import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.cors import CORSMiddleware

from app.core.csrf import CSRFMiddleware

METHODS = ["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"]
DETAIL = "CSRF validation failed. Missing or invalid CSRF token."


def make_client(*, enabled=True, cookies=None):
    app = FastAPI()
    calls = []

    @app.api_route("/{path:path}", methods=METHODS)
    def endpoint(path: str):
        calls.append(path)
        return {"ok": True}

    app.add_middleware(CSRFMiddleware, enabled=enabled)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["https://suoops.com"],
        allow_credentials=True,
        allow_methods=METHODS,
        allow_headers=["X-CSRF-Token"],
    )
    return TestClient(app, cookies=cookies), calls


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("cookie,header", [
    (None, None),
    ("test-csrf-token", None),
    (None, "test-csrf-token"),
    ("test-csrf-token", "different-token"),
])
def test_invalid_csrf_returns_explicit_forbidden_without_calling_endpoint(method, cookie, header):
    client, calls = make_client(cookies={"csrf_token": cookie} if cookie else None)
    headers = {"Origin": "https://suoops.com"}
    if header:
        headers["X-CSRF-Token"] = header
    response = client.request(method, "/protected", headers=headers)
    assert response.status_code == 403
    assert response.json() == {"detail": DETAIL}
    assert response.headers["access-control-allow-origin"] == "https://suoops.com"
    assert calls == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_matching_csrf_pair_preserves_protected_requests(method):
    client, calls = make_client(cookies={"csrf_token": "test-csrf-token"})
    response = client.request(method, "/protected", headers={"X-CSRF-Token": "test-csrf-token"})
    assert response.status_code == 200
    assert calls == ["protected"]


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_safe_methods_remain_available_without_csrf(method):
    client, calls = make_client()
    assert client.request(method, "/protected").status_code == 200
    assert calls == ["protected"]


@pytest.mark.parametrize("path", [
    "/auth/login",
    "/webhooks/whatsapp",
    "/webhooks/paystack",
    "/public/ride/rider-token/status",
    "/public/ride/rider-token/location",
    "/public/group/group-token/join",
    "/public/repeats/repeat-token/skip",
    "/public/stays/bookings/stay-token/guest-id",
])
def test_existing_exempt_routes_remain_available(path):
    client, calls = make_client()
    assert client.post(path).status_code == 200
    assert calls == [path.lstrip("/")]


def test_disabled_middleware_preserves_nonproduction_behavior():
    client, calls = make_client(enabled=False)
    assert client.post("/protected").status_code == 200
    assert calls == ["protected"]


@pytest.mark.parametrize("path", ["/public/quotes/quote-token/approve", "/public/quotes/quote-token/decline"])
def test_quote_decision_links_work_without_a_session(path):
    # Customers approve or decline by the unguessable token in the link; they have no CSRF cookie.
    client, calls = make_client()
    assert client.post(path, headers={"Origin": "https://suoops.com"}).status_code == 200
    assert calls == [path.lstrip("/")]


def test_one_click_email_unsubscribe_works_without_a_session():
    # Mail providers POST List-Unsubscribe-Post without cookies; the signed token authorises it.
    client, calls = make_client()
    assert client.post("/ai/retention/unsubscribe?token=signed").status_code == 200
    assert client.post("/ai/retention/other").status_code == 403
    assert calls == ["ai/retention/unsubscribe"]

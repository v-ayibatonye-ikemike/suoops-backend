"""OAuth redirect_uri must be restricted to the configured frontend origins,
and the OAuth state must be single-use."""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import pytest

from app.api import routes_oauth
from app.core.config import settings


class _FakeRedis:
    def __init__(self):
        self.values: dict[str, str] = {}

    def setex(self, key, ttl, value):
        self.values[key] = value

    def get(self, key):
        return self.values.get(key)

    def delete(self, key):
        self.values.pop(key, None)

    def pipeline(self):
        outer = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def get(self, key):
                self.ops.append(("get", key))

            def delete(self, key):
                self.ops.append(("delete", key))

            def execute(self):
                out = []
                for op, key in self.ops:
                    if op == "get":
                        out.append(outer.get(key))
                    else:
                        existed = key in outer.values
                        outer.delete(key)
                        out.append(int(existed))
                return out

        return _Pipe()


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(routes_oauth, "_get_redis_client", lambda: fake)
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://suoops.com", raising=False)
    return fake


@pytest.mark.parametrize(
    "uri",
    [
        "https://evil.example/steal",
        "https://suoops.com.evil.example/cb",
        "https://suoops.com@evil.example/cb",
        "//evil.example/cb",
        "javascript:alert(1)",
        "http://suoops.com/cb",
    ],
)
def test_untrusted_redirect_uri_falls_back_to_frontend(fake_redis, uri):
    assert routes_oauth._safe_redirect_uri(uri) == "https://suoops.com"


def test_trusted_redirect_uri_kept(fake_redis):
    assert routes_oauth._safe_redirect_uri("https://suoops.com/auth/callback") == "https://suoops.com/auth/callback"
    assert routes_oauth._safe_redirect_uri("https://www.suoops.com/x") == "https://www.suoops.com/x"


def test_navigate_callback_never_forwards_code_to_evil_origin(client, fake_redis):
    # Even a state stored before this fix with an evil URI is not honoured.
    fake_redis.setex("oauth:state:abc", 600, "https://evil.example/steal")
    resp = client.get(
        "/auth/oauth/google/callback",
        params={"code": "c0de", "state": "abc"},
        headers={"accept": "text/html", "sec-fetch-mode": "navigate"},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 307)
    location = urlparse(resp.headers["location"])
    assert location.netloc == "suoops.com"
    assert parse_qs(location.query)["code"] == ["c0de"]


def test_json_callback_state_is_single_use(client, fake_redis, monkeypatch):
    calls = []

    class _Svc:
        async def authenticate_with_code(self, provider, code):
            calls.append(code)
            from app.services.oauth_service import OAuthProviderError

            raise OAuthProviderError("nope")

    monkeypatch.setattr(routes_oauth, "create_oauth_service", lambda db: _Svc())
    fake_redis.setex("oauth:state:once", 600, "https://suoops.com")
    first = client.get(
        "/auth/oauth/google/callback",
        params={"code": "c", "state": "once"},
        headers={"accept": "application/json"},
    )
    second = client.get(
        "/auth/oauth/google/callback",
        params={"code": "c", "state": "once"},
        headers={"accept": "application/json"},
    )
    assert first.status_code == 400
    assert second.status_code == 401
    assert calls == ["c"]

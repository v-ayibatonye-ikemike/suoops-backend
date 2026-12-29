import pytest
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware

from app.core.config import ProdSettings, hsts_header_value

_PROD_KWARGS = dict(
    _env_file=None,
    DATABASE_URL="sqlite:///:memory:",
    WHATSAPP_API_KEY="test-whatsapp-key",
    WHATSAPP_APP_SECRET="test-whatsapp-app-secret",
    WHATSAPP_VERIFY_TOKEN="test-unique-verify-token",
    PAYSTACK_SECRET="test-paystack-secret",
    JWT_SECRET="test-jwt-secret-key-at-least-32-characters",
    BREVO_API_KEY="test-brevo-key",
    OAUTH_STATE_SECRET="test-oauth-state-secret",
    TELEMETRY_INGEST_KEY="test-telemetry-key",
)


@pytest.fixture
def production_cors(monkeypatch):
    monkeypatch.delenv("CORS_ALLOW_ORIGINS", raising=False)
    monkeypatch.delenv("CORS_ALLOW_ORIGIN_REGEX", raising=False)
    settings = ProdSettings(**_PROD_KWARGS)
    return CORSMiddleware(
        app=Starlette(),
        allow_origins=settings.CORS_ALLOW_ORIGINS,
        allow_origin_regex=settings.CORS_ALLOW_ORIGIN_REGEX,
        allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    )


@pytest.mark.parametrize(
    "origin",
    ["https://suoops.com", "https://www.suoops.com", "https://support.suoops.com"],
)
def test_production_cors_allows_current_sites(production_cors, origin):
    assert production_cors.is_allowed_origin(origin)


@pytest.mark.parametrize(
    "origin",
    [
        "https://suoops-frontend.vercel.app",
        "https://suoops-support.vercel.app",
        "https://suoops-frontend-abc123-ikemike.vercel.app",
        "https://untrusted.example",
        "http://localhost:3000",
    ],
)
def test_production_cors_rejects_retired_and_untrusted_sites(production_cors, origin):
    assert not production_cors.is_allowed_origin(origin)


def test_env_production_alias_normalised_to_prod():
    assert ProdSettings(**{**_PROD_KWARGS, "ENV": "production"}).ENV == "prod"
    assert ProdSettings(**{**_PROD_KWARGS, "ENV": " Production "}).ENV == "prod"


def test_production_missing_secrets_enforced_with_production_alias():
    kwargs = {**_PROD_KWARGS, "ENV": "production", "TELEMETRY_INGEST_KEY": None}
    with pytest.raises(ValueError):
        ProdSettings(**kwargs)


def test_production_hsts_never_below_one_year():
    settings = ProdSettings(**{**_PROD_KWARGS, "ENV": "production", "HSTS_SECONDS": 0})
    assert settings.HSTS_SECONDS == 31_536_000
    assert hsts_header_value(settings.HSTS_SECONDS) == "max-age=31536000; includeSubDomains; preload"


def test_hsts_zero_never_sends_preload():
    assert hsts_header_value(0) == "max-age=0"
    assert "preload" not in hsts_header_value(3600)

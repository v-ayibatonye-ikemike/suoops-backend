import hashlib
import hmac
import ssl
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.connection import ConnectionPool, SSLConnection

from app.api import routes_webhooks
from app.api.main import app
from app.core import redis_utils
from app.core.config import BaseAppSettings, ProdSettings, get_settings, settings
from app.core.config import TestSettings as AppTestSettings
from app.workers.celery_app import _create_celery


@pytest.fixture
def production_values():
    return {
        "DATABASE_URL": "sqlite:///:memory:",
        "WHATSAPP_API_KEY": "test-whatsapp-key",
        "WHATSAPP_APP_SECRET": "test-whatsapp-app-secret",
        "WHATSAPP_VERIFY_TOKEN": "test-unique-verification-token",
        "PAYSTACK_SECRET": "test-paystack-secret",
        "JWT_SECRET": "test-signing-secret-at-least-32-characters",
        "BREVO_API_KEY": "test-email-key",
        "OAUTH_STATE_SECRET": "test-oauth-state-secret",
        "TELEMETRY_INGEST_KEY": "test-telemetry-key",
    }


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("ENV", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("environment", ["prod", "production", " Production "])
def test_production_aliases_are_canonical(environment, production_values):
    configured = BaseAppSettings(_env_file=None, ENV=environment, **production_values)
    assert configured.ENV == "prod"


@pytest.mark.parametrize("environment", ["prod", "production"])
@pytest.mark.parametrize(
    "missing",
    [
        "DATABASE_URL",
        "WHATSAPP_API_KEY",
        "WHATSAPP_APP_SECRET",
        "PAYSTACK_SECRET",
        "JWT_SECRET",
        "BREVO_API_KEY",
        "OAUTH_STATE_SECRET",
        "TELEMETRY_INGEST_KEY",
    ],
)
def test_production_aliases_reject_missing_secrets(environment, missing, production_values):
    production_values[missing] = ""
    with pytest.raises(ValidationError, match=f"Missing required production settings: {missing}"):
        BaseAppSettings(_env_file=None, ENV=environment, **production_values)


def test_production_validation_does_not_disclose_secret_values(production_values):
    production_values["WHATSAPP_APP_SECRET"] = ""
    with pytest.raises(ValidationError) as error:
        BaseAppSettings(_env_file=None, ENV="production", **production_values)
    assert production_values["WHATSAPP_API_KEY"] not in str(error.value)
    assert production_values["JWT_SECRET"] not in str(error.value)


@pytest.mark.parametrize("secret", ["change_me", "short"])
def test_production_alias_rejects_insecure_signing_keys(secret, production_values):
    production_values["JWT_SECRET"] = secret
    with pytest.raises(ValidationError, match="Insecure default secrets in production"):
        BaseAppSettings(_env_file=None, ENV="production", **production_values)


@pytest.mark.parametrize("environment", ["development", "testing"])
def test_nonproduction_aliases_preserve_development_behavior(environment):
    configured = BaseAppSettings(_env_file=None, ENV=environment)
    assert configured.ENV == {"development": "dev", "testing": "test"}[environment]


@pytest.mark.parametrize(
    "app_environment,environment,expected_class,expected_environment",
    [
        ("production", "test", ProdSettings, "prod"),
        ("testing", "production", AppTestSettings, "test"),
        (None, " Production ", ProdSettings, "prod"),
    ],
)
def test_settings_factory_respects_environment_precedence(
    monkeypatch, production_values, app_environment, environment, expected_class, expected_environment
):
    for name, value in production_values.items():
        monkeypatch.setenv(name, value)
    if app_environment is not None:
        monkeypatch.setenv("APP_ENV", app_environment)
    monkeypatch.setenv("ENV", environment)
    configured = get_settings()
    assert isinstance(configured, expected_class)
    assert configured.ENV == expected_environment


def test_unknown_environment_fails_instead_of_using_development(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production-typo")
    with pytest.raises(ValidationError, match="Unsupported application environment"):
        get_settings()


def test_production_webhook_rejects_missing_authentication(monkeypatch, production_values):
    configured = BaseAppSettings(_env_file=None, ENV="production", **production_values)
    monkeypatch.setattr(settings, "ENV", configured.ENV)
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", None)
    enqueue = Mock()
    monkeypatch.setattr(routes_webhooks.whatsapp_queue, "enqueue_message", enqueue)
    response = TestClient(app).post("/webhooks/whatsapp", json={"entry": []})
    assert response.status_code == 500
    enqueue.assert_not_called()


@pytest.mark.parametrize("valid_signature", [True, False])
def test_webhook_verifies_signature_before_enqueueing(monkeypatch, valid_signature):
    secret = "test-webhook-secret"
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", secret)
    enqueue = Mock()
    monkeypatch.setattr(routes_webhooks.whatsapp_queue, "enqueue_message", enqueue)
    body = b'{"entry":[]}'
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest() if valid_signature else "invalid"
    response = TestClient(app).post(
        "/webhooks/whatsapp", content=body, headers={"x-hub-signature-256": f"sha256={signature}"}
    )
    assert response.status_code == (200 if valid_signature else 401)
    if valid_signature:
        enqueue.assert_called_once_with({"entry": []})
    else:
        enqueue.assert_not_called()


@pytest.mark.parametrize("configured", [None, "required", " REQUIRED "])
def test_redis_tls_requires_certificate_and_hostname_verification(monkeypatch, configured):
    monkeypatch.setattr(settings, "REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setattr(settings, "REDIS_SSL_CERT_REQS", configured)
    options = redis_utils.get_ssl_options()
    assert options is not None
    assert options["ssl_cert_reqs"] == ssl.CERT_REQUIRED
    assert options["ssl_check_hostname"] is True
    assert options["ssl_ca_certs"] == redis_utils.get_ca_cert_path()
    connection = SSLConnection(**options)
    assert connection.cert_reqs == ssl.CERT_REQUIRED
    assert connection.check_hostname is True
    context = redis_utils.get_ssl_context()
    assert context is not None
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize("configured", ["invalid", "", " "])
def test_invalid_redis_tls_configuration_fails_closed(monkeypatch, configured):
    monkeypatch.setattr(settings, "REDIS_SSL_CERT_REQS", configured)
    with pytest.raises(ValueError, match="REDIS_SSL_CERT_REQS must be"):
        redis_utils.normalize_cert_reqs()


@pytest.mark.parametrize("configured", ["none", "optional"])
def test_production_rejects_disabled_redis_server_authentication(monkeypatch, configured):
    monkeypatch.setattr(settings, "ENV", "prod")
    monkeypatch.setattr(settings, "REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setattr(settings, "REDIS_SSL_CERT_REQS", configured)
    with pytest.raises(ValueError, match="must be required in production"):
        redis_utils.get_ssl_options()


def test_development_can_explicitly_disable_redis_verification(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setattr(settings, "REDIS_SSL_CERT_REQS", "none")
    options = redis_utils.get_ssl_options()
    assert options == {"ssl_cert_reqs": ssl.CERT_NONE, "ssl_check_hostname": False}


def test_redis_url_applies_verification_and_ca_for_pool_and_scheduler(monkeypatch, tmp_path):
    ca_path = tmp_path / "redis-ca.pem"
    monkeypatch.setattr(settings, "REDIS_SSL_CERT_REQS", "required")
    monkeypatch.setattr(settings, "REDIS_SSL_CA_CERTS", str(ca_path))
    url = "rediss://localhost:6379/0?ssl_cert_reqs=none&ssl_check_hostname=false&socket_timeout=5"
    prepared = redis_utils.prepare_redis_url(url)
    assert prepared is not None
    query = parse_qs(urlparse(prepared).query)
    assert query["ssl_cert_reqs"] == ["required"]
    assert query["ssl_check_hostname"] == ["true"]
    assert query["ssl_ca_certs"] == [str(ca_path)]
    assert query["socket_timeout"] == ["5"]
    pool = ConnectionPool.from_url(prepared)
    assert pool.connection_kwargs["ssl_check_hostname"] is True
    assert pool.connection_kwargs["ssl_ca_certs"] == str(ca_path)
    assert redis_utils.prepare_redis_url(url, add_ssl_params=False) == url


def test_celery_broker_and_result_backend_share_verified_tls(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "rediss://localhost:6379/0")
    monkeypatch.setattr(settings, "REDIS_SSL_CERT_REQS", "required")
    celery = _create_celery()
    for options in [celery.conf.broker_use_ssl, celery.conf.redis_backend_use_ssl]:
        assert options["ssl_cert_reqs"] == ssl.CERT_REQUIRED
        assert options["ssl_check_hostname"] is True
        assert options["ssl_ca_certs"] == redis_utils.get_ca_cert_path()
    assert "ssl_check_hostname=true" in celery.conf.redbeat_redis_url


@pytest.mark.parametrize("url", ["", "redis://localhost:6379/0"])
def test_non_tls_redis_connections_are_unchanged(monkeypatch, url):
    monkeypatch.setattr(settings, "REDIS_URL", url)
    assert redis_utils.get_ssl_options() is None
    assert redis_utils.get_ssl_context() is None
    assert redis_utils.prepare_redis_url(url) == url

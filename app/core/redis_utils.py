"""Utility helpers for consistent Redis TLS configuration."""

from __future__ import annotations

import ssl
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import certifi

from app.core.config import settings

_BASE_DIR = Path(__file__).resolve().parents[1]
_DEFAULT_REDIS_CA = _BASE_DIR / "certs" / "redis-ca.pem"
_ALLOWED_CERT_REQS = {"none", "optional", "required"}


def _add_query_param(url: str, key: str, value: str | None) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if value is None:
        query.pop(key, None)
    else:
        query[key] = [value]
    new_query = urlencode(query, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def get_ca_cert_path() -> str:
    """Return CA bundle path, defaulting to the bundled managed-Redis cert."""
    if settings.REDIS_SSL_CA_CERTS:
        return settings.REDIS_SSL_CA_CERTS
    if _DEFAULT_REDIS_CA.exists():
        return str(_DEFAULT_REDIS_CA)
    return certifi.where()


def normalize_cert_reqs(value: str | None = None) -> str:
    """Validate certificate requirements without silently disabling TLS verification."""
    configured = settings.REDIS_SSL_CERT_REQS if value is None else value
    candidate = "required" if configured is None else configured.strip().lower()
    if candidate not in _ALLOWED_CERT_REQS:
        raise ValueError("REDIS_SSL_CERT_REQS must be none, optional, or required")
    if settings.ENV.lower() in {"prod", "production"} and candidate != "required":
        raise ValueError("Redis TLS certificate verification must be required in production")
    return candidate


def map_cert_reqs(value: str | None = None) -> ssl.VerifyMode:
    """Map ssl_cert_reqs string to ssl module constant."""
    normalized = normalize_cert_reqs(value)
    mapping = {
        "none": ssl.CERT_NONE,
        "optional": ssl.CERT_OPTIONAL,
        "required": ssl.CERT_REQUIRED,
    }
    return mapping[normalized]


def prepare_redis_url(url: str | None, add_ssl_params: bool = True) -> str | None:
    """Append TLS query params to Redis URL when using rediss.

    Args:
        url: The Redis URL
        add_ssl_params: If True, add ssl_cert_reqs to URL. Set False for Celery
                       which uses broker_use_ssl config instead.
    """
    if not url:
        return url
    if url.startswith("rediss://") and add_ssl_params:
        requirements = normalize_cert_reqs()
        url = _add_query_param(url, "ssl_cert_reqs", requirements)
        url = _add_query_param(url, "ssl_check_hostname", "false" if requirements == "none" else "true")
        url = _add_query_param(url, "ssl_ca_certs", None if requirements == "none" else get_ca_cert_path())
    return url


def get_ssl_context() -> ssl.SSLContext | None:
    """Return a properly configured SSL context for managed Redis (rediss://)."""
    url = settings.REDIS_URL
    if not url or not url.startswith("rediss://"):
        return None

    # Create SSL context
    context = ssl.create_default_context()
    cert_reqs = map_cert_reqs()
    context.check_hostname = cert_reqs != ssl.CERT_NONE
    context.verify_mode = cert_reqs

    if cert_reqs != ssl.CERT_NONE:
        ca_certs = get_ca_cert_path()
        context.load_verify_locations(ca_certs)

    return context


def get_ssl_options() -> dict[str, Any] | None:
    """Return verified TLS options accepted by Redis and Celery."""
    url = settings.REDIS_URL
    if not url or not url.startswith("rediss://"):
        return None

    requirements = map_cert_reqs()
    options: dict[str, Any] = {
        "ssl_cert_reqs": requirements,
        "ssl_check_hostname": requirements != ssl.CERT_NONE,
    }
    if requirements != ssl.CERT_NONE:
        options["ssl_ca_certs"] = get_ca_cert_path()
    return options

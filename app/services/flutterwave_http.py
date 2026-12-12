"""Flutterwave HTTP traffic shares Paystack's allowlisted payment egress."""

from __future__ import annotations

import httpx

from app.core.config import settings


def flutterwave_client(timeout: float = 20.0) -> httpx.Client:
    """Keep the legacy Flutterwave proxy only when no shared proxy is set."""
    proxy = settings.PAYSTACK_PROXY or settings.FLUTTERWAVE_TRANSFER_PROXY
    if proxy:
        return httpx.Client(timeout=timeout, proxy=proxy)
    return httpx.Client(timeout=timeout)

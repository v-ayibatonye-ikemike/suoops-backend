"""Short-lived live-provider readiness shared by every checkout surface."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Literal, TypedDict

from redis.exceptions import RedisError

from app.core.config import settings
from app.db.redis_client import get_redis_client
from app.services.ninja_identity import NinjaIdentityClient, VerificationError, configured

logger = logging.getLogger(__name__)
READINESS_TTL_SECONDS = 90


class InternationalActivation(TypedDict):
    ready: bool
    state: Literal[
        "paused", "provider_configuration_required", "provider_approval_required",
        "identity_activation_required", "ready",
    ]
    message: str


def _readiness_key() -> str:
    config = [settings.NINJA_API_KEY, settings.NINJA_FLOW_ID, settings.NINJA_WEBHOOK_SECRET]
    fingerprint = hashlib.sha256(json.dumps(config).encode()).hexdigest()
    return f"payments:live-identity:{fingerprint}"


def live_identity_ready() -> bool:
    if not configured():
        return False
    try:
        return get_redis_client().get(_readiness_key()) == "ready"
    except RedisError:
        logger.exception("Live identity readiness unavailable; new card checkouts remain disabled")
        return False


def refresh_live_identity_readiness() -> bool:
    if not configured():
        return False
    client = get_redis_client()
    key = _readiness_key()
    try:
        NinjaIdentityClient().validate_flow(settings.NINJA_FLOW_ID or "")
    except VerificationError:
        client.delete(key)
        logger.warning("Ninja live identity activation is not yet confirmed", exc_info=True)
        return False
    client.set(key, "ready", ex=READINESS_TTL_SECONDS)
    return True


def international_activation() -> InternationalActivation:
    if settings.ESCROW_HOLD_BANK_TRANSFER_ONLY:
        return {
            "ready": False, "state": "paused",
            "message": "International card payments are paused by the platform. Local bank transfers remain available.",
        }
    provider = settings.ESCROW_COLLECTOR_PROVIDER
    secret = settings.FLUTTERWAVE_SECRET if provider == "flutterwave" else settings.PAYSTACK_SECRET
    if provider not in {"flutterwave", "paystack"} or not settings.ESCROW_ENABLED or not secret:
        return {
            "ready": False, "state": "provider_configuration_required",
            "message": "International card payments are waiting for collection-provider configuration.",
        }
    approved = (
        settings.FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED
        if provider == "flutterwave" else settings.PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED
    )
    if not approved:
        return {
            "ready": False, "state": "provider_approval_required",
            "message": "International card payments are waiting for approval from the current collection provider.",
        }
    if not live_identity_ready():
        return {
            "ready": False, "state": "identity_activation_required",
            "message": "Waiting for live Ninja identity readiness. Availability updates automatically once "
            "live credentials, the required flow and provider access are configured and confirmed.",
        }
    return {
        "ready": True, "state": "ready",
        "message": "International card payments activate automatically for verified merchants with online payments "
        "enabled. Customers pay naira-priced invoices; their bank handles currency conversion.",
    }

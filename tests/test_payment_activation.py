from unittest.mock import Mock, patch

import httpx
import pytest
from redis.exceptions import ConnectionError

from app.core.config import settings
from app.services import payment_activation as activation
from app.services.merchant_payment_policy import merchant_cards_available
from app.services.ninja_identity import NinjaIdentityClient, VerificationError
from tests import test_merchant_verification as verification_cases

flow = verification_cases.flow


class ReadinessStore:
    def __init__(self):
        self.now = 0.0
        self.values = {}

    def get(self, key):
        value = self.values.get(key)
        return value[0] if value and value[1] > self.now else None

    def set(self, key, value, *, ex):
        self.values[key] = (value, self.now + ex)

    def delete(self, key):
        self.values.pop(key, None)


@pytest.fixture
def ready_config(monkeypatch, flow):
    for key, value in {
        "NINJA_ENABLED": True, "NINJA_API_KEY": "sk_fixture", "NINJA_FLOW_ID": flow.id,
        "NINJA_WEBHOOK_SECRET": "fixture-signing-value-at-least-thirty-two-characters",
        "ESCROW_HOLD_BANK_TRANSFER_ONLY": False, "ESCROW_ENABLED": True,
        "ESCROW_COLLECTOR_PROVIDER": "flutterwave", "FLUTTERWAVE_SECRET": "fixture-not-a-secret",
        "FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED": True,
        "PAYSTACK_SECRET": "sk_test_fixture", "PAYSTACK_INTERNATIONAL_PAYMENTS_APPROVED": True,
    }.items():
        monkeypatch.setattr(settings, key, value)
    store = ReadinessStore()
    monkeypatch.setattr(activation, "get_redis_client", lambda: store)
    return store


def test_provider_readiness_activates_without_changing_configuration(ready_config, flow):
    attempts = Mock(side_effect=[VerificationError("Provider activation pending", 503), [flow.model_dump()]])
    with patch.object(NinjaIdentityClient, "_request", attempts):
        assert not activation.international_activation()["ready"]
        assert not activation.refresh_live_identity_readiness()
        assert not activation.live_identity_ready()
        assert activation.refresh_live_identity_readiness()
        assert activation.international_activation()["state"] == "ready"
        assert activation.live_identity_ready()
    assert attempts.call_count == 2
    for call in attempts.call_args_list:
        assert call.args == ("GET", "/api/flows")


def test_readiness_uses_only_a_read_only_live_provider_request(ready_config, flow):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json=[flow.model_dump()])

    client = httpx.Client(transport=httpx.MockTransport(respond))
    with patch("app.services.ninja_identity.httpx.Client", return_value=client):
        assert activation.refresh_live_identity_readiness()
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert str(requests[0].url).startswith("https://api.ninja.boucloud.io/api/flows?")


def test_readiness_expires_at_ninety_seconds_if_monitor_stops(ready_config, flow):
    with patch.object(NinjaIdentityClient, "_request", return_value=[flow.model_dump()]):
        assert activation.refresh_live_identity_readiness()
    ready_config.now = 89.999
    assert activation.international_activation()["ready"]
    ready_config.now = 90
    assert not activation.international_activation()["ready"]


def test_provider_failure_revokes_previous_readiness_and_logs(ready_config, flow, caplog):
    with patch.object(NinjaIdentityClient, "_request", return_value=[flow.model_dump()]):
        assert activation.refresh_live_identity_readiness()
    with patch.object(NinjaIdentityClient, "_request", side_effect=VerificationError("Provider unavailable")):
        assert not activation.refresh_live_identity_readiness()
    assert not activation.live_identity_ready()
    assert "activation is not yet confirmed" in caplog.text
    assert settings.NINJA_API_KEY not in caplog.text


@pytest.mark.parametrize("changes", [
    {"sandbox": True}, {"status": "disabled"}, {"selfie_required": False},
    {"liveness_required": False}, {"selfie_threshold": 84}, {"global_aml": True},
])
def test_inadequate_live_flow_cannot_activate_cards(ready_config, flow, changes):
    with patch.object(NinjaIdentityClient, "_request", return_value=[{**flow.model_dump(), **changes}]):
        assert not activation.refresh_live_identity_readiness()
    assert not activation.international_activation()["ready"]


@pytest.mark.parametrize("field,value", [
    ("NINJA_ENABLED", False), ("NINJA_API_KEY", "sk_sandbox_fixture"),
    ("NINJA_API_KEY", None), ("NINJA_FLOW_ID", None), ("NINJA_WEBHOOK_SECRET", "short"),
])
def test_unconfigured_or_disabled_identity_never_calls_provider(ready_config, monkeypatch, field, value):
    monkeypatch.setattr(settings, field, value)
    with patch.object(NinjaIdentityClient, "_request") as provider:
        assert not activation.refresh_live_identity_readiness()
        assert not activation.live_identity_ready()
        assert not activation.international_activation()["ready"]
    provider.assert_not_called()


@pytest.mark.parametrize("field,value", [
    ("NINJA_API_KEY", "sk_rotated"), ("NINJA_FLOW_ID", "vf_rotated"),
    ("NINJA_WEBHOOK_SECRET", "rotated-signing-value-at-least-thirty-two-characters"),
])
def test_old_readiness_cannot_authorize_changed_credentials(ready_config, flow, monkeypatch, field, value):
    with patch.object(NinjaIdentityClient, "_request", return_value=[flow.model_dump()]):
        assert activation.refresh_live_identity_readiness()
    monkeypatch.setattr(settings, field, value)
    assert not activation.live_identity_ready()


@pytest.mark.parametrize("field,value,state", [
    ("ESCROW_HOLD_BANK_TRANSFER_ONLY", True, "paused"),
    ("ESCROW_ENABLED", False, "provider_configuration_required"),
    ("ESCROW_COLLECTOR_PROVIDER", "unknown", "provider_configuration_required"),
    ("FLUTTERWAVE_SECRET", None, "provider_configuration_required"),
    ("FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED", False, "provider_approval_required"),
])
def test_emergency_pause_and_collector_approval_always_win(ready_config, flow, monkeypatch, field, value, state):
    with patch.object(NinjaIdentityClient, "_request", return_value=[flow.model_dump()]):
        assert activation.refresh_live_identity_readiness()
    monkeypatch.setattr(settings, field, value)
    result = activation.international_activation()
    assert not result["ready"]
    assert result["state"] == state


def test_paystack_approval_does_not_authorize_flutterwave_or_switch_collectors(ready_config, monkeypatch):
    monkeypatch.setattr(settings, "FLUTTERWAVE_INTERNATIONAL_PAYMENTS_APPROVED", False)
    assert activation.international_activation()["state"] == "provider_approval_required"
    assert settings.ESCROW_COLLECTOR_PROVIDER == "flutterwave"


def test_redis_failure_fails_closed_and_is_logged(ready_config, monkeypatch, caplog):
    monkeypatch.setattr(activation, "get_redis_client", Mock(side_effect=ConnectionError("fixture")))
    assert not activation.live_identity_ready()
    assert not activation.international_activation()["ready"]
    assert "new card checkouts remain disabled" in caplog.text
    with pytest.raises(ConnectionError):
        activation.refresh_live_identity_readiness()


def test_platform_activation_cannot_bypass_individual_merchant_verification(ready_config, flow, monkeypatch):
    with patch.object(NinjaIdentityClient, "_request", return_value=[flow.model_dump()]):
        assert activation.refresh_live_identity_readiness()
    monkeypatch.setattr("app.services.merchant_payment_policy.merchant_verified", lambda _: False)
    assert not merchant_cards_available(Mock())
    monkeypatch.setattr("app.services.merchant_payment_policy.merchant_verified", lambda _: True)
    assert merchant_cards_available(Mock())


@pytest.mark.parametrize("provider", ["flutterwave", "paystack"])
def test_collectors_recheck_readiness_even_with_stale_card_metadata(ready_config, monkeypatch, provider):
    from app.services.collections.flutterwave import FlutterwaveCollectionProvider
    from app.services.collections.paystack import PaystackCollectionProvider

    monkeypatch.setattr(settings, "ESCROW_COLLECTOR_PROVIDER", provider)
    response = {
        "status": "success" if provider == "flutterwave" else True,
        "data": {"link": "https://checkout.example", "authorization_url": "https://checkout.example"},
    }
    with patch("httpx.Client") as client:
        post = client.return_value.__enter__.return_value.post
        post.return_value.json.return_value = response
        collector = FlutterwaveCollectionProvider() if provider == "flutterwave" else PaystackCollectionProvider()
        collector.initialize_hold_charge(
            amount_kobo=50000, reference="INVPAY-fixture", customer_email="fixture@example.test",
            customer_phone=None, customer_name=None, callback_url="https://suoops.com/pay/fixture",
            narration="Invoice", metadata={"cards_allowed": True},
        )
    body = post.call_args.kwargs["json"]
    assert body.get("payment_options", body.get("channels")) in ("banktransfer", ["bank_transfer"])


def test_monitor_is_registered_and_scheduled_every_minute_without_stale_jobs(monkeypatch):
    from app.workers.celery_app import _create_celery, celery_app
    from app.workers.tasks.payment_activation_tasks import refresh_identity_readiness

    monkeypatch.setattr(settings, "ENV", "production")
    scheduled = _create_celery()
    job = scheduled.conf.beat_schedule["payments-refresh-identity-readiness"]
    assert job["task"] == refresh_identity_readiness.name
    assert job["schedule"].minute == set(range(60))
    assert job["options"]["expires"] == 55
    assert refresh_identity_readiness.name in celery_app.tasks
    assert refresh_identity_readiness.soft_time_limit == 40
    assert refresh_identity_readiness.time_limit == 50
    scheduled.close()


def test_worker_task_publishes_live_readiness_without_a_paid_verification(ready_config, flow):
    from app.workers.tasks.payment_activation_tasks import refresh_identity_readiness

    with patch.object(NinjaIdentityClient, "_request", return_value=[flow.model_dump()]) as provider:
        assert refresh_identity_readiness() == {"ready": True}
    assert activation.live_identity_ready()
    assert provider.call_args.args == ("GET", "/api/flows")

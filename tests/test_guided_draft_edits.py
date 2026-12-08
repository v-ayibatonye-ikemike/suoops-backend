"""Focused editing and cross-worker durability contracts."""

import json
import time
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest

from app.bot import draft_store as store
from app.bot import onboarding_flow as flow
from app.bot import product_invoice_flow as products


class SharedRedis:
    def __init__(self):
        self.values = {}
        self.expiry = {}

    def setex(self, key, ttl, value):
        self.values[key] = value
        self.expiry[key] = time.time() + ttl
        return True

    def get(self, key):
        if self.expiry.get(key, 0) <= time.time():
            self.values.pop(key, None)
        return self.values.get(key)

    def delete(self, key):
        return self.values.pop(key, None) is not None

    def eval(self, script, count, key, expected):
        if self.get(key) != expected:
            return 0
        self.delete(key)
        return 1


@pytest.fixture
def shared(monkeypatch):
    redis = SharedRedis()
    monkeypatch.setattr(flow, "_redis", lambda: redis)
    monkeypatch.setattr(store, "get_redis_client", lambda: redis)
    monkeypatch.setattr(products, "get_redis_client", lambda: redis)
    flow._sessions.clear()
    return redis


@pytest.fixture
def draft(shared):
    session = flow.OnboardingSession(
        user_id=7,
        step="review",
        customer_name="Joy",
        customer_phone="08012345678",
        amount=12000,
        description="shirt, cap",
        currency="NGN",
        lines=[
            {"description": "shirt", "quantity": 2, "unit_price": 5000},
            {"description": "cap", "quantity": 1, "unit_price": 2000},
        ],
    )
    flow._save_session("23480", session)
    return session


def reply(draft, text):
    if text in {"onb_send", "onb_edit", "onb_cancel"}:
        text = f"onb_{flow._review_token(draft)}_{text.removeprefix('onb_')}"
    return flow.handle_onboarding_reply(draft, Mock(), "23480", text)


def test_stale_review_cannot_confirm_changed_customer_or_total(draft):
    client = Mock()
    flow._send_review(client, "23480", draft)
    stale = client.send_interactive_buttons.call_args.args[2][0]["id"]
    reply(draft, "change customer to Ada")
    assert flow.handle_onboarding_reply(draft, client, "23480", stale) is None
    assert flow.get_onboarding_session("23480").customer_name == "Ada"
    assert reply(draft, "send")["customer_name"] == "Ada"


def test_guided_operation_identity_survives_reload_and_is_distinct_for_new_drafts(draft):
    before = reply(draft, "send")["source_message_key"]
    loaded = flow.get_onboarding_session("23480")
    assert reply(loaded, "send")["source_message_key"] == before
    assert flow.OnboardingSession(user_id=draft.user_id).operation_key != before


def test_targeted_customer_edit_preserves_every_other_field(draft):
    old = deepcopy(draft.__dict__)
    assert reply(draft, "onb_edit") is None
    assert draft.step == "edit_field"
    reply(draft, "customer")
    assert draft.step == "edit_customer_name"
    reply(draft, "Ada")
    assert draft.customer_name == "Ada"
    for key in ("amount", "lines", "description", "customer_phone", "currency", "due_date", "user_id"):
        assert getattr(draft, key) == old[key]
    assert draft.step == "review"


def test_quantity_correction_preserves_other_items_and_requires_send(draft):
    assert reply(draft, "make it 5 shirts") is None
    assert draft.amount == 27000
    assert draft.lines[0]["quantity"] == 5
    assert draft.lines[1] == {"description": "cap", "quantity": 1, "unit_price": 2000}
    assert draft.customer_name == "Joy"
    confirmed = reply(draft, "onb_send")
    assert confirmed["amount"] == 27000
    assert flow.get_onboarding_session("23480").step == "review"


@pytest.mark.parametrize("text", ["make it 0 shirts", "make it 101 shirts", "make it 4"])
def test_unsafe_or_ambiguous_quantities_leave_draft_unchanged(draft, text):
    old = deepcopy(draft.lines)
    reply(draft, text)
    assert draft.lines == old
    assert draft.amount == 12000


def test_phone_and_date_corrections_preserve_finances(draft):
    reply(draft, "change customer to Ada")
    reply(draft, "use phone")
    reply(draft, "+2348098765432")
    reply(draft, "tomorrow")
    assert draft.customer_name == "Ada"
    assert draft.customer_phone == "+2348098765432"
    assert draft.amount == 12000
    assert draft.due_date == (date.today() + timedelta(days=1)).isoformat()
    assert reply(draft, "send")["due_date"] == draft.due_date


def test_item_edit_preserves_optional_phone_and_due_date(draft):
    draft.customer_phone = ""
    draft.due_date = "2030-01-01"
    reply(draft, "edit")
    reply(draft, "items")
    reply(draft, "5000 shoe, 4000 belt")
    assert draft.step == "review"
    assert draft.amount == 9000
    assert len(draft.lines) == 2
    assert draft.customer_phone == ""
    assert draft.due_date == "2030-01-01"


@pytest.mark.parametrize("text", ["USD 50 shirt", "-500 shirt", "6000 shirts4", "4 shirts 6000", "0 shirt"])
def test_unsafe_financial_edits_do_not_mutate_existing_values(draft, text):
    old = deepcopy(draft.lines)
    reply(draft, "edit")
    reply(draft, "items")
    reply(draft, text)
    assert draft.lines == old
    assert draft.amount == 12000
    assert draft.currency == "NGN"


def test_stale_send_button_cannot_confirm_mid_edit(draft):
    reply(draft, "edit")
    reply(draft, "customer")
    assert reply(draft, "onb_send") is None
    assert draft.customer_name == "Joy"
    assert draft.step == "edit_customer_name"
    assert flow.get_onboarding_session("23480") is not None


@pytest.mark.parametrize("command", ["cancel", "onb_cancel", "no"])
def test_cancel_does_not_resurrect_review(draft, command):
    reply(draft, command)
    assert flow.get_onboarding_session("23480") is None


def test_onboarding_canonical_value_overrides_stale_cache(shared, draft):
    other_worker = flow.OnboardingSession(user_id=7, customer_name="Ada")
    flow._save_session("23480", other_worker)
    flow._sessions["23480"] = draft
    assert flow.get_onboarding_session("23480").customer_name == "Ada"
    shared.delete(flow._redis_key("23480"))
    flow._sessions["23480"] = draft
    assert flow.get_onboarding_session("23480") is None


def test_onboarding_restart_and_expiry(shared, draft):
    flow._sessions.clear()
    assert flow.get_onboarding_session("23480").lines == draft.lines
    shared.expiry[flow._redis_key("23480")] = 0
    assert flow.get_onboarding_session("23480") is None


def test_shared_helper_decimal_owner_restart_ttl_delete(shared):
    store.save_draft("pending_price", "+23480", {"user_id": 7, "price": Decimal("12.34")}, 90)
    assert store.load_draft("pending_price", "23480") == {"user_id": 7, "price": "12.34"}
    key = store._key("pending_price", "23480")
    assert 85 < shared.expiry[key] - time.time() <= 90
    shared.expiry[key] = 0
    assert store.load_draft("pending_price", "23480") is None
    with pytest.raises(ValueError):
        store.save_draft("pending_price", "23480", {"price": 5}, 90)
    shared.setex(key, 90, json.dumps({"price": 5}))
    with pytest.raises(store.DraftStorageError):
        store.load_draft("pending_price", "23480")
    store.delete_draft("pending_price", "23480")
    assert store.load_draft("pending_price", "23480") is None


def test_product_cart_shared_restart_precision_expiry_and_stale_confirm(shared):
    cart = products.CartSession(user_id=7, items=[products.CartItem(3, "shirt", 2, Decimal("12.34"))])
    products.save_cart("+23480", cart)
    loaded = products.get_cart("23480")
    assert loaded.user_id == 7
    assert loaded.total == Decimal("24.68")
    changed = products.get_cart("23480")
    changed.items[0].quantity = 4
    products.save_cart("23480", changed)
    assert not products.consume_cart("23480", loaded)
    assert products.consume_cart("23480", changed)
    assert products.get_cart("23480") is None
    products.save_cart("23480", cart)
    shared.expiry[products._cart_key("23480")] = 0
    assert products.get_cart("23480") is None


@pytest.mark.parametrize("operation", ["save", "load", "delete"])
def test_failures_are_explicit_not_cached_success(shared, draft, monkeypatch, operation):
    def fail(*args):
        raise ConnectionError("offline")

    method = {"save": "setex", "load": "get", "delete": "delete"}[operation]
    monkeypatch.setattr(shared, method, fail)
    actions = {
        "save": lambda: store.save_draft("test", "23480", {"user_id": 7}, 60),
        "load": lambda: store.load_draft("test", "23480"),
        "delete": lambda: store.delete_draft("test", "23480"),
    }
    with pytest.raises(store.DraftStorageError):
        actions[operation]()
    onboarding_actions = {
        "save": lambda: flow._save_session("23480", draft),
        "load": lambda: flow.get_onboarding_session("23480"),
        "delete": lambda: flow.clear_onboarding("23480"),
    }
    with pytest.raises(store.DraftStorageError):
        onboarding_actions[operation]()


@pytest.mark.parametrize("text", ["-2 shirt", "1.5 shirt", "+5 shirt", "0.5 shirt"])
def test_product_negative_and_fractional_quantities_are_not_guessed(text):
    assert products._parse_item_entries(text) == []

from unittest.mock import Mock

import pytest

from app.core.config import settings
from app.models import models
from app.services import storefront_orders
from tests.test_storefront_checkout_safety import INBOX, REQUESTS
from tests.test_storefront_checkout_safety import manual_store as manual_store

BUYER = "2348099990000"


@pytest.fixture
def chat(monkeypatch):
    """WhatsApp sends, with a controllable set of open 24-hour windows."""
    send = Mock(return_value=True)
    open_chats: set[str] = set()
    monkeypatch.setattr(settings, "WHATSAPP_API_KEY", "test")
    monkeypatch.setattr("app.bot.whatsapp_client.WhatsAppClient.send_text", send)
    monkeypatch.setattr("app.bot.conversation_window.is_window_open", lambda phone: phone in open_chats)
    return send, open_chats


def test_buyer_links_whatsapp_with_their_tracking_code(client, db_session, request, chat):
    _, _, payload, notify = request.getfixturevalue("manual_store")
    send, open_chats = chat
    url = client.post(REQUESTS, json=payload).json()["tracking_url"]
    token = url.rsplit("/", 1)[1]
    assert storefront_orders.handle_buyer_message(db_session, BUYER, "Hello there") is None
    assert "couldn't find" in storefront_orders.handle_buyer_message(db_session, BUYER, "TRK-" + "x" * 30)
    reply = storefront_orders.handle_buyer_message(db_session, BUYER, f"Hi, send me updates. Code: TRK-{token}")
    assert "Request received" in reply and url in reply and "Reply TRACK" in reply
    stored = db_session.query(models.StorefrontRequest).one()
    db_session.refresh(stored)
    assert stored.whatsapp_updates_to == BUYER
    assert "Request received" in storefront_orders.handle_buyer_message(db_session, f"+{BUYER}", " Track ")

    request_id = client.get(INBOX).json()["items"][0]["id"]
    notify.reset_mock()
    open_chats.add(BUYER)
    assert client.delete(f"{INBOX}/{request_id}").status_code == 204
    send.assert_called_once()
    assert send.call_args.args[0] == BUYER and "could not take" in send.call_args.args[1]
    notify.assert_not_called()


def test_buyer_updates_fall_back_to_email_outside_the_window(client, db_session, request, chat):
    _, _, payload, notify = request.getfixturevalue("manual_store")
    send, _ = chat
    url = client.post(REQUESTS, json=payload).json()["tracking_url"]
    storefront_orders.handle_buyer_message(db_session, BUYER, "TRK-" + url.rsplit("/", 1)[1])
    request_id = client.get(INBOX).json()["items"][0]["id"]
    notify.reset_mock()
    assert client.delete(f"{INBOX}/{request_id}").status_code == 204
    send.assert_not_called()
    assert notify.call_args.args[0] == payload["customer_email"]


def test_phone_buyers_already_chatting_get_updates_without_linking(client, request, chat):
    _, _, payload, notify = request.getfixturevalue("manual_store")
    send, open_chats = chat
    open_chats.add("2348012345678")
    payload.update(customer_email=None, customer_phone="08012345678")
    assert client.post(REQUESTS, json=payload).status_code == 201
    buyer_messages = [call for call in send.call_args_list if call.args[0] == "2348012345678"]
    assert len(buyer_messages) == 1 and "received your order request" in buyer_messages[0].args[1]


@pytest.mark.asyncio
async def test_whatsapp_bot_routes_tracking_codes_before_other_commands(client, db_session, request):
    from app.bot.whatsapp_adapter import WhatsAppHandler

    _, _, payload, _ = request.getfixturevalue("manual_store")
    token = client.post(REQUESTS, json=payload).json()["tracking_url"].rsplit("/", 1)[1]
    bot = Mock()
    await WhatsAppHandler(bot, Mock(), db_session)._handle_text_message(BUYER, {"text": f"TRK-{token}"})
    assert bot.send_text.call_args.args[0] == BUYER
    assert "updates for this order" in bot.send_text.call_args.args[1]

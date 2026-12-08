from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot import message_delivery as delivery
from app.bot import message_processing as processing
from app.bot.invoice_intent_processor import InvoiceIntentProcessor
from app.bot.nlp_service import NLPService
from app.bot.whatsapp_adapter import WhatsAppHandler
from app.bot.whatsapp_client import WhatsAppClient
from app.db.base_class import Base
from app.models.models import Invoice, User
from app.models.whatsapp_models import WhatsAppInbound, WhatsAppOutbound
from app.services.invoice_service import InvoiceService
from app.utils.feature_gate import platform_fee_kobo

REAL_SEND_TEXT = WhatsAppClient.send_text


def test_cold_worker_resolves_every_model_foreign_key_without_loading_api():
    code = """
import sys
import app.workers.tasks
from app.db.base_class import Base
from sqlalchemy.orm import configure_mappers

assert "app.api.main" not in sys.modules
configure_mappers()
reviewer = Base.metadata.tables["invoice"].c.payment_reviewed_by_admin_id
assert next(iter(reviewer.foreign_keys)).column.table.name == "admin_users"
for table in Base.metadata.tables.values():
    for foreign_key in table.foreign_keys:
        assert foreign_key.column is not None
print("worker-models-ready")
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).parents[1],
        env={
            **os.environ,
            "ENV": "test",
            "REDIS_URL": "",
            "DATABASE_URL": "sqlite:///:memory:",
            "AWS_EC2_METADATA_DISABLED": "true",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "worker-models-ready" in result.stdout


def incoming(message_id="wamid.invoice-1", text="Invoice Joy 6000 shirts"):
    return {"from": "+2348012345678", "message_id": message_id, "text": text, "type": "text"}


@pytest.fixture
def merchant(db_session, monkeypatch):
    user = User(
        name="Test Merchant",
        phone="+2348012345678",
        phone_verified=True,
        business_name="Test Shop",
        bank_name="Test Bank",
        account_number="1234567890",
        account_name="Test Merchant",
        wallet_balance_kobo=1_000_000,
    )
    db_session.add(user)
    db_session.commit()
    monkeypatch.setattr(InvoiceService, "_generate_pdf", lambda *args: None)
    monkeypatch.setattr(InvoiceService, "_sync_wallet_balance", lambda *args: None)
    monkeypatch.setattr(
        "app.workers.tasks.welcome_tasks.send_daily_professionalism_score.delay",
        Mock(),
    )
    return user


@pytest.fixture
def service(db_session, merchant):
    return InvoiceService(db_session, Mock(), cache=None)


def invoice_data(key):
    return {
        "customer_name": "Joy",
        "amount": Decimal("6000"),
        "channel": "whatsapp",
        "source_message_key": key,
        "lines": [{"description": "Shirts", "quantity": 1, "unit_price": Decimal("6000")}],
    }


def test_replayed_incoming_has_one_durable_identity(db_session):
    key = processing.accept_payload(incoming())[0]
    for _ in range(10):
        assert processing.accept_payload(incoming()) == [key]
    assert db_session.query(WhatsAppInbound).count() == 1
    _, token = processing.claim_message(key)
    assert processing.claim_message(key) is None
    processing.finish_message(key, token)
    assert processing.claim_message(key) is None


def test_batch_preserves_all_messages_and_receipts(db_session):
    payload = {
        "entry": [
            {
                "id": "business",
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "phone-id"},
                            "messages": [
                                {"id": "message-a", "from": "2348012345678", "type": "text", "text": {"body": "Hello"}},
                                {"id": "message-b", "from": "2348012345678", "type": "text", "text": {"body": "Help"}},
                            ],
                            "statuses": [
                                {
                                    "id": "outgoing-a",
                                    "recipient_id": "2348012345678",
                                    "status": "delivered",
                                    "timestamp": "1",
                                }
                            ],
                        }
                    }
                ],
            }
        ]
    }
    keys = processing.accept_payload(payload)
    assert len(set(keys)) == 3
    assert len(processing.accept_payload(payload)) == 3
    assert db_session.query(WhatsAppInbound).count() == 3


def test_conversation_waits_for_previous_message(db_session):
    first = processing.accept_payload(incoming("first"))[0]
    second = processing.accept_payload(incoming("second"))[0]
    assert processing.claim_message(second) is None
    _, token = processing.claim_message(first)
    assert processing.claim_message(second) is None
    processing.finish_message(first, token)
    assert processing.claim_message(second) is not None


def test_expired_lease_recovers_with_new_token(db_session):
    key = processing.accept_payload(incoming())[0]
    _, old_token = processing.claim_message(key)
    from app.models.whatsapp_models import WhatsAppConversation

    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.query(WhatsAppInbound).update({WhatsAppInbound.available_at: past})
    db_session.query(WhatsAppConversation).update({WhatsAppConversation.available_at: past})
    db_session.commit()
    _, token = processing.claim_message(key)
    assert token != old_token
    processing.finish_message(key, old_token)
    db_session.expire_all()
    assert db_session.get(WhatsAppInbound, key).state == "processing"
    processing.finish_message(key, token)
    db_session.expire_all()
    assert db_session.get(WhatsAppInbound, key).state == "completed"


def test_invoice_replay_after_wallet_exhaustion_is_free(service, merchant, db_session):
    fee = platform_fee_kobo(6000, channel="manual")
    merchant.wallet_balance_kobo = fee
    db_session.commit()
    invoice = service.create_invoice(merchant.id, invoice_data("one-operation"))
    assert merchant.wallet_balance_kobo == 0
    invoice.created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)
    db_session.commit()
    assert service.create_invoice(merchant.id, invoice_data("one-operation")).id == invoice.id
    assert merchant.wallet_balance_kobo == 0
    assert db_session.query(Invoice).count() == 1


def test_identical_new_messages_are_separate_sales(service, merchant, db_session):
    before = merchant.wallet_balance_kobo
    first = service.create_invoice(merchant.id, invoice_data("first-operation"))
    second = service.create_invoice(merchant.id, invoice_data("second-operation"))
    assert first.id != second.id
    assert merchant.wallet_balance_kobo == before - 2 * platform_fee_kobo(6000, channel="manual")


def test_failed_invoice_commit_rolls_back_fee(service, merchant, db_session, monkeypatch):
    before = merchant.wallet_balance_kobo
    merchant_id = merchant.id
    original_commit = db_session.commit
    monkeypatch.setattr(db_session, "commit", Mock(side_effect=RuntimeError("commit interrupted")))
    with pytest.raises(RuntimeError, match="commit interrupted"):
        service.create_invoice(merchant_id, invoice_data("failed-operation"))
    db_session.rollback()
    monkeypatch.setattr(db_session, "commit", original_commit)
    assert db_session.get(User, merchant_id).wallet_balance_kobo == before
    assert db_session.query(Invoice).count() == 0


def queued_reply(db_session, monkeypatch):
    monkeypatch.setattr(WhatsAppClient, "send_text", REAL_SEND_TEXT)
    key = processing.accept_payload(incoming())[0]
    for _ in range(3):
        with delivery.message_context(key), delivery.reply_purpose("invoice.receipt"):
            assert WhatsAppClient("test-key").send_text("+2348012345678", "Invoice created. Delivery queued.")
    assert db_session.query(WhatsAppOutbound).count() == 1
    return db_session.query(WhatsAppOutbound).one()


def provider(monkeypatch, response=None, error=None):
    monkeypatch.setattr(WhatsAppClient, "_is_test_mode", staticmethod(lambda: False))
    monkeypatch.setattr(delivery.settings, "WHATSAPP_API_KEY", "test-key")
    monkeypatch.setattr(delivery.settings, "WHATSAPP_PHONE_NUMBER_ID", "test-phone")
    post = Mock(side_effect=error, return_value=response)
    monkeypatch.setattr(delivery.requests, "post", post)
    return post


def test_recorded_reply_is_not_sent_twice(db_session, monkeypatch):
    row = queued_reply(db_session, monkeypatch)
    post = provider(monkeypatch, Mock(status_code=200, json=lambda: {"messages": [{"id": "wamid.out"}]}))
    delivery.deliver_reply(row.key)
    delivery.deliver_reply(row.key)
    db_session.expire_all()
    assert post.call_count == 1
    assert row.state == "sent"
    assert row.provider_id == "wamid.out"


def test_timeout_is_uncertain_not_automatically_resent(db_session, monkeypatch):
    row = queued_reply(db_session, monkeypatch)
    post = provider(monkeypatch, error=requests.ReadTimeout("response lost"))
    delivery.deliver_reply(row.key)
    delivery.flush_replies()
    db_session.expire_all()
    assert post.call_count == 1
    assert row.state == "uncertain"
    delivery.reconcile_receipt(
        {
            "biz_opaque_callback_data": row.key,
            "id": "wamid.accepted",
            "status": "delivered",
        }
    )
    db_session.expire_all()
    assert row.state == "delivered"
    delivery.reconcile_receipt({"id": "wamid.accepted", "status": "sent"})
    db_session.expire_all()
    assert row.state == "delivered"


def test_explicit_rejection_retries_but_not_ambiguous_server_error(db_session, monkeypatch):
    row = queued_reply(db_session, monkeypatch)
    provider(monkeypatch, Mock(status_code=429))
    delivery.deliver_reply(row.key)
    db_session.expire_all()
    assert row.state == "pending"
    row.available_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.commit()
    provider(monkeypatch, Mock(status_code=503))
    delivery.deliver_reply(row.key)
    db_session.expire_all()
    assert row.state == "uncertain"


async def test_exact_report_asks_price_without_creating(merchant, db_session):
    client = Mock(spec=WhatsAppClient)
    client.send_interactive_buttons.return_value = True
    processor = InvoiceIntentProcessor(db_session, client)
    parsed = NLPService().parse_text("Invoice Mr Tonye 08162088344, 6000 shirts4")
    await processor.handle(merchant.phone, parsed, incoming())
    assert db_session.query(Invoice).count() == 0
    body = client.send_interactive_buttons.call_args.args[1]
    assert "4 Shirts" in body
    assert "total or the price of each" in body
    assert "Nothing created or charged" in body


async def test_failure_rolls_back_before_one_truthful_error(merchant, db_session, monkeypatch):
    client = Mock(spec=WhatsAppClient)
    handler = WhatsAppHandler(client, NLPService(), db_session)
    monkeypatch.setattr(handler, "_auto_create_support_ticket", lambda *args: None)

    async def fail(*args):
        db_session.add(User(phone=merchant.phone, name="Duplicate"))
        db_session.flush()

    monkeypatch.setattr(handler, "_handle_text_message", fail)
    key = processing.accept_payload(incoming())[0]
    with delivery.message_context(key) as context:
        await handler.handle_incoming(incoming())
    assert context.failed
    db_session.query(User).count()
    assert client.send_text.call_count == 1
    assert "not with your message format" in client.send_text.call_args.args[1]


def test_concurrent_claim_is_exclusive(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    engine = create_engine(f"sqlite:///{tmp_path / 'inbox.db'}", connect_args={"timeout": 10})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(processing, "SessionLocal", sessions)
    key = processing.accept_payload(incoming())[0]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: processing.claim_message(key), range(8)))
    assert sum(result is not None for result in results) == 1
    engine.dispose()


def test_concurrent_invoice_creation_charges_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    engine = create_engine(f"sqlite:///{tmp_path / 'invoices.db'}", connect_args={"timeout": 10})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(InvoiceService, "_generate_pdf", lambda *args: None)
    monkeypatch.setattr(InvoiceService, "_sync_wallet_balance", lambda *args: None)
    with sessions() as db:
        user = User(
            name="Merchant",
            phone="+2348012345678",
            phone_verified=True,
            bank_name="Test Bank",
            account_number="1234567890",
            account_name="Merchant",
            wallet_balance_kobo=1_000_000,
        )
        db.add(user)
        db.commit()
        merchant_id = user.id

    def create_one(_):
        with sessions() as db:
            return (
                InvoiceService(db, Mock())
                .create_invoice(
                    merchant_id,
                    invoice_data("concurrent-operation"),
                )
                .id
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(create_one, range(4)))
    assert len(set(ids)) == 1
    with sessions() as db:
        assert db.query(Invoice).count() == 1
        assert db.get(User, merchant_id).wallet_balance_kobo == 1_000_000 - platform_fee_kobo(6000, channel="manual")
    engine.dispose()


@pytest.mark.parametrize("reply, expected", [("each", "24000"), ("total", "6000")])
async def test_clarification_is_persisted_then_creates_exact_total(
    merchant,
    db_session,
    monkeypatch,
    reply,
    expected,
):
    client = Mock(spec=WhatsAppClient)
    client.send_interactive_buttons.return_value = True
    processor = InvoiceIntentProcessor(db_session, client)
    service = InvoiceService(db_session, Mock(), cache=None)
    monkeypatch.setattr("app.bot.invoice_intent_processor.build_invoice_service", lambda *args, **kwargs: service)
    monkeypatch.setattr(processor, "_notify_customer", Mock(return_value=False))
    parsed = NLPService().parse_text("Invoice Mr Tonye 08162088344, 6000 shirts4")
    await processor.handle(merchant.phone, parsed, incoming())
    restarted = InvoiceIntentProcessor(db_session, client)
    monkeypatch.setattr(restarted, "_notify_customer", Mock(return_value=False))
    assert await restarted.handle_clarification(merchant.phone, reply)
    invoice = db_session.query(Invoice).one()
    assert invoice.amount == Decimal(expected)
    assert invoice.lines[0].quantity == 4
    assert invoice.lines[0].unit_price * 4 == invoice.amount


@pytest.mark.parametrize("reply", ["clarify_total", "clarify_each"])
async def test_clarification_button_through_durable_handler(merchant, db_session, monkeypatch, reply):
    from app.bot.draft_store import load_draft
    from app.models.support_models import SupportTicket

    monkeypatch.setattr(WhatsAppClient, "send_text", REAL_SEND_TEXT)
    monkeypatch.setattr(WhatsAppClient, "mark_read", Mock())
    client = WhatsAppClient("test-key")
    initial = incoming("durable-draft", "Invoice Joy 08012345678, 6000 shirts4")
    key = processing.accept_payload(initial)[0]
    with delivery.message_context(key):
        await WhatsAppHandler(client, NLPService(), db_session).handle_incoming(initial)
    assert load_draft("clarification", merchant.phone) is not None
    assert db_session.query(Invoice).count() == 0
    before = db_session.get(User, merchant.id).wallet_balance_kobo
    prompt = db_session.query(WhatsAppOutbound).one().payload["interactive"]
    button_id = next(
        button["reply"]["id"]
        for button in prompt["action"]["buttons"]
        if button["reply"]["id"].endswith("_" + reply.removeprefix("clarify_"))
    )

    response = {
        "from": merchant.phone,
        "message_id": "durable-draft-choice",
        "type": "interactive",
        "button_id": button_id,
        "button_title": "6000 total" if reply == "clarify_total" else "6000 each",
    }
    key = processing.accept_payload(response)[0]
    with delivery.message_context(key):
        await WhatsAppHandler(client, NLPService(), db_session).handle_incoming(response)
    assert db_session.query(SupportTicket).count() == 0
    invoice = db_session.query(Invoice).one()
    expected = Decimal("6000" if reply == "clarify_total" else "24000")
    assert invoice.amount == expected
    assert invoice.lines[0].quantity == 4
    assert invoice.lines[0].unit_price * 4 == expected
    assert db_session.get(User, merchant.id).wallet_balance_kobo == before - platform_fee_kobo(
        expected, channel="manual"
    )
    assert load_draft("clarification", merchant.phone) is None


async def test_old_clarification_button_cannot_confirm_new_draft(merchant, db_session, service, monkeypatch):
    client = Mock(spec=WhatsAppClient)
    processor = InvoiceIntentProcessor(db_session, client)
    monkeypatch.setattr("app.bot.invoice_intent_processor.build_invoice_service", lambda *args, **kwargs: service)
    monkeypatch.setattr(processor, "_notify_customer", Mock(return_value=False))
    for customer, amount in [("Joy", 6000), ("Ada", 8000)]:
        parsed = NLPService().parse_text(f"Invoice {customer}, {amount} shirts4")
        with delivery.message_context(f"draft-{customer}"):
            await processor.handle(merchant.phone, parsed, {})
        if customer == "Joy":
            stale_button = client.send_interactive_buttons.call_args.args[2][0]["id"]
    before = db_session.get(User, merchant.id).wallet_balance_kobo
    with delivery.message_context("stale-choice"):
        assert await processor.handle_clarification(merchant.phone, stale_button)
    assert db_session.query(Invoice).count() == 0
    assert db_session.get(User, merchant.id).wallet_balance_kobo == before


async def test_editing_ambiguous_line_preserves_clear_items_and_due_date(merchant, db_session, service, monkeypatch):
    from app.bot.draft_store import load_draft

    client = Mock(spec=WhatsAppClient)
    processor = InvoiceIntentProcessor(db_session, client)
    monkeypatch.setattr("app.bot.invoice_intent_processor.build_invoice_service", lambda *args, **kwargs: service)
    monkeypatch.setattr(processor, "_notify_customer", Mock(return_value=False))
    parsed = NLPService().parse_text("Invoice Joy, 6000 shirts4, 2 caps at 1000 each")
    parsed.entities["due_date"] = "2050-01-03T00:00:00+00:00"
    await processor.handle(merchant.phone, parsed, {})
    assert await processor.handle_clarification(merchant.phone, "edit")
    saved = load_draft("clarification", merchant.phone)["data"]
    assert len(saved["lines"]) == 2
    assert saved["due_date"].startswith("2050-01-03")
    assert await processor.handle_clarification(merchant.phone, "4 shirts at 2000 each")
    invoice = db_session.query(Invoice).one()
    assert invoice.amount == Decimal("10000")
    assert len(invoice.lines) == 2
    assert invoice.lines[1].quantity == 2
    assert invoice.lines[1].unit_price == Decimal("1000")
    assert invoice.due_date.date().isoformat() == "2050-01-03"


async def test_retry_after_saved_invoice_does_not_create_or_charge_again(merchant, db_session, service, monkeypatch):
    client = Mock(spec=WhatsAppClient)
    processor = InvoiceIntentProcessor(db_session, client)
    monkeypatch.setattr("app.bot.invoice_intent_processor.build_invoice_service", lambda *args, **kwargs: service)
    monkeypatch.setattr(processor, "_notify_customer", Mock(return_value=False))
    receipt = Mock(side_effect=RuntimeError("receipt formatting failed"))
    monkeypatch.setattr(processor, "_notify_business", receipt)
    before = db_session.get(User, merchant.id).wallet_balance_kobo
    with delivery.message_context("draft-original"):
        await processor.handle(merchant.phone, NLPService().parse_text("Invoice Joy, 6000 shirts4"), {})
    with delivery.message_context("first-confirmation"):
        with pytest.raises(RuntimeError, match="receipt formatting failed"):
            await processor.handle_clarification(merchant.phone, "total")
    assert db_session.query(Invoice).count() == 1
    receipt.side_effect = None
    with delivery.message_context("new-confirmation-message"):
        assert await processor.handle_clarification(merchant.phone, "total")
    assert db_session.query(Invoice).count() == 1
    assert db_session.get(User, merchant.id).wallet_balance_kobo == before - platform_fee_kobo(6000, channel="manual")


async def test_new_reply_after_partial_notification_keeps_one_customer_outbox_entry(
    merchant, db_session, service, monkeypatch
):
    monkeypatch.setattr(WhatsAppClient, "send_text", REAL_SEND_TEXT)
    processor = InvoiceIntentProcessor(db_session, WhatsAppClient("test-key"))
    monkeypatch.setattr("app.bot.invoice_intent_processor.build_invoice_service", lambda *args, **kwargs: service)
    original_receipt = processor._notify_business
    monkeypatch.setattr(processor, "_notify_business", Mock(side_effect=RuntimeError("receipt failed")))
    with delivery.message_context("original-invoice"):
        await processor.handle(merchant.phone, NLPService().parse_text("Invoice Joy 08012345678, 6000 shirts4"), {})
    with delivery.message_context("first-button-reply") as first:
        with pytest.raises(RuntimeError, match="receipt failed"):
            await processor.handle_clarification(merchant.phone, "total")
    assert "original-invoice" in first.reply_keys
    queued = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").all()
    assert len(queued) == 1
    monkeypatch.setattr(processor, "_notify_business", original_receipt)
    with delivery.message_context("later-retry") as retry:
        assert await processor.handle_clarification(merchant.phone, "total")
    assert "original-invoice" in retry.reply_keys
    assert db_session.query(Invoice).count() == 1
    assert db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").count() == 1
    assert all(row.inbound_key == "original-invoice" for row in queued)


async def test_voice_transcript_uses_shared_text_router(merchant, db_session, monkeypatch):
    client = Mock(spec=WhatsAppClient)
    client.get_media_url = AsyncMock(return_value="https://example.invalid/audio")
    client.download_media = AsyncMock(return_value=b"synthetic audio")
    handler = WhatsAppHandler(client, NLPService(), db_session)
    handler.voice_processor._text_handler = AsyncMock()
    handler.voice_processor._speech_service_factory = lambda: Mock(transcribe_audio=AsyncMock(return_value="total"))
    monkeypatch.setattr("app.bot.voice_message_processor.settings.FEATURE_VOICE_ENABLED", True)
    await handler.voice_processor.process(merchant.phone, "synthetic-id", {"message_id": "voice-id"})
    call = handler.voice_processor._text_handler.call_args
    assert call.args[0] == merchant.phone
    assert call.args[1] == {
        "message_id": "voice-id",
        "type": "text",
        "text": "total",
        "is_speech": True,
    }
    client.send_text.assert_not_called()


def test_durable_acceptance_survives_broker_failure(db_session, monkeypatch):
    from app.queue.whatsapp_queue import dispatch_messages, enqueue_message
    from app.workers.tasks.messaging_tasks import process_whatsapp_inbound

    monkeypatch.setattr(process_whatsapp_inbound, "apply_async", Mock(side_effect=RuntimeError("broker unavailable")))
    keys = enqueue_message(incoming())
    dispatch_messages(keys)
    row = db_session.query(WhatsAppInbound).one()
    assert row.state == "pending"
    assert row.payload["message_id"] == incoming()["message_id"]


def test_restart_after_invoice_commit_resumes_receipt_without_new_fee(
    service,
    merchant,
    db_session,
    monkeypatch,
):
    from app.models.whatsapp_models import WhatsAppConversation

    monkeypatch.setattr(WhatsAppClient, "send_text", REAL_SEND_TEXT)
    key = processing.accept_payload(incoming())[0]
    processing.claim_message(key)
    invoice = service.create_invoice(merchant.id, invoice_data(key))
    after_charge = merchant.wallet_balance_kobo
    past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.query(WhatsAppInbound).update({WhatsAppInbound.available_at: past})
    db_session.query(WhatsAppConversation).update({WhatsAppConversation.available_at: past})
    db_session.commit()
    processing.process_message(key)
    processing.process_message(key)
    db_session.expire_all()
    assert db_session.get(WhatsAppInbound, key).state == "completed"
    assert db_session.query(Invoice).one().id == invoice.id
    assert merchant.wallet_balance_kobo == after_charge
    assert db_session.query(WhatsAppOutbound).filter_by(purpose="invoice.receipt").count() == 1


def test_every_bot_message_surface_uses_durable_outbox(db_session, monkeypatch):
    monkeypatch.setattr(WhatsAppClient, "send_text", REAL_SEND_TEXT)
    key = processing.accept_payload(incoming())[0]
    client = WhatsAppClient("test-key")
    to = "+2348012345678"
    with delivery.message_context(key):
        assert client.send_text(to, "Text")
        assert client.send_document(to, "https://example.invalid/invoice.pdf", "invoice.pdf")
        assert client.send_image(to, "https://example.invalid/image.jpg")
        assert client.send_template(to, "invoice", "en")
        assert client.send_interactive_buttons(to, "Choose", [{"id": "total", "title": "Total"}])
        assert client.send_interactive_list(to, "Choose", "Items", [{"title": "Items", "rows": []}])
    assert db_session.query(WhatsAppOutbound).count() == 6
    assert {row.payload["type"] for row in db_session.query(WhatsAppOutbound)} == {
        "text",
        "document",
        "image",
        "template",
        "interactive",
    }


async def test_restart_after_draft_transition_does_not_apply_input_twice(merchant, db_session, monkeypatch):
    from app.bot.onboarding_flow import (
        get_onboarding_session,
        handle_onboarding_reply,
        start_guided_invoice,
    )

    client = Mock(spec=WhatsAppClient)
    session = start_guided_invoice(client, merchant.phone, merchant.id, customer_name="Joy")
    key = processing.accept_payload(incoming("amount-step", "5000 shirt"))[0]
    with delivery.message_context(key):
        handle_onboarding_reply(session, client, merchant.phone, "5000 shirt")
    handler = WhatsAppHandler(client, NLPService(), db_session)
    text_handler = AsyncMock(side_effect=AssertionError("Input must not be applied twice"))
    monkeypatch.setattr(handler, "_handle_text_message", text_handler)
    with delivery.message_context(key):
        await handler.handle_incoming(incoming("amount-step", "5000 shirt"))
    text_handler.assert_not_called()
    restored = get_onboarding_session(merchant.phone)
    assert restored.customer_name == "Joy"
    assert restored.amount == 5000
    assert restored.step == "phone"


async def test_multiple_clarifications_keep_clear_lines(merchant, db_session, monkeypatch):
    client = Mock(spec=WhatsAppClient)
    client.send_interactive_buttons.return_value = True
    processor = InvoiceIntentProcessor(db_session, client)
    service = InvoiceService(db_session, Mock(), cache=None)
    monkeypatch.setattr("app.bot.invoice_intent_processor.build_invoice_service", lambda *args, **kwargs: service)
    parsed = NLPService().parse_text("Invoice Joy, 1000 wig, 6000 shirts4, 5000 shoes2")
    await processor.handle(merchant.phone, parsed, {})
    assert await processor.handle_clarification(merchant.phone, "each")
    assert db_session.query(Invoice).count() == 0
    assert await processor.handle_clarification(merchant.phone, "total")
    invoice = db_session.query(Invoice).one()
    assert invoice.amount == Decimal("30000")
    assert [(line.quantity, line.unit_price) for line in invoice.lines] == [
        (1, Decimal("1000")),
        (4, Decimal("6000")),
        (2, Decimal("2500")),
    ]


async def test_guided_due_date_is_saved_as_datetime(merchant, db_session, monkeypatch):
    processor = InvoiceIntentProcessor(db_session, Mock(spec=WhatsAppClient))
    service = InvoiceService(db_session, Mock(), cache=None)
    data = invoice_data("dated-invoice")
    data["due_date"] = "2030-01-02"
    await processor._create_invoice(service, merchant.id, merchant.phone, data, {})
    assert db_session.query(Invoice).one().due_date.date() == dt.date(2030, 1, 2)

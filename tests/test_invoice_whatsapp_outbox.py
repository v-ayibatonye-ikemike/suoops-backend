import asyncio
import datetime as dt
from unittest.mock import Mock

import pytest
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.bot import message_delivery as delivery
from app.core.config import settings
from app.models.models import Invoice, User
from app.models.support_models import SupportTicket
from app.models.whatsapp_models import WhatsAppInbound, WhatsAppOutbound
from app.services.invoice_whatsapp import invoice_delivery_evidence
from app.services.notification.service import NotificationService
from app.services.pdf_service import PDFService


@pytest.fixture
def web_delivery(db_session, monkeypatch):
    seller = User(
        name="Durable seller",
        phone="+2348111000001",
        bank_name="Bank",
        account_number="0123456789",
        wallet_balance_kobo=100000,
    )
    db_session.add(seller)
    db_session.commit()
    monkeypatch.setattr(PDFService, "generate_invoice_pdf", lambda *args, **kwargs: "https://example.com/invoice.pdf")
    monkeypatch.setattr(settings, "WHATSAPP_API_KEY", "test-key")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "test-number")
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PAYMENT", "invoice_pdf")
    background = Mock()
    monkeypatch.setattr(BackgroundTasks, "add_task", background)
    monkeypatch.setattr("app.workers.tasks.generate_invoice_pdf_async.delay", Mock())
    monkeypatch.setattr("app.workers.tasks.welcome_tasks.send_daily_professionalism_score.delay", Mock())
    app.dependency_overrides[get_current_user_id] = lambda: seller.id
    with TestClient(app) as client:
        yield seller, client, background
    app.dependency_overrides.pop(get_current_user_id, None)


def create_invoice(client, **changes):
    return client.post(
        "/invoices/",
        json={
            "customer_name": "Buyer",
            "customer_phone": "0811 100 0002",
            "amount": 10000,
            "lines": [{"description": "Cake", "quantity": 1, "unit_price": 10000}],
            **changes,
        },
    )


def test_web_save_commits_dispatch_and_retries_do_not_charge_or_send_twice(db_session, web_delivery):
    seller, client, background = web_delivery
    first = create_invoice(client)
    assert first.status_code == 200, first.text
    db_session.refresh(seller)
    balance = seller.wallet_balance_kobo
    second = create_invoice(client)
    assert second.status_code == 200, second.text
    assert second.json()["invoice_id"] == first.json()["invoice_id"]
    db_session.refresh(seller)
    assert seller.wallet_balance_kobo == balance
    assert db_session.query(Invoice).count() == 1
    job = db_session.query(WhatsAppOutbound).one()
    assert job.inbound_key is None
    assert job.payload["to"] == "2348111000002"
    assert first.json()["delivery_status"]["whatsapp"] == "queued"
    assert background.call_count == 2
    delivery.flush_replies(invoice_id=job.invoice_id)
    db_session.expire_all()
    messages = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").all()
    assert len(messages) == 1
    assert messages[0].payload["type"] == "template"
    assert messages[0].payload["template"]["components"][0]["type"] == "header"
    assert messages[0].state == "test"
    delivery.flush_replies(invoice_id=job.invoice_id)
    assert db_session.query(WhatsAppOutbound).count() == 2
    assert db_session.query(WhatsAppInbound).count() == 0


def test_dispatch_failure_rolls_back_invoice_and_wallet_together(db_session, web_delivery, monkeypatch):
    seller, client, _ = web_delivery
    starting_balance = seller.wallet_balance_kobo

    def reject(*args):
        raise ValueError("Delivery could not be saved")

    monkeypatch.setattr("app.services.invoice_whatsapp.queue_invoice_delivery", reject)
    response = create_invoice(client)
    assert response.status_code == 400
    db_session.rollback()
    db_session.refresh(seller)
    assert seller.wallet_balance_kobo == starting_balance
    assert db_session.query(Invoice).count() == 0
    assert db_session.query(WhatsAppOutbound).count() == 0


def test_insufficient_wallet_never_commits_dispatch(db_session, web_delivery):
    seller, client, _ = web_delivery
    seller.wallet_balance_kobo = 0
    db_session.commit()
    response = create_invoice(client)
    assert response.status_code in {402, 403}
    assert db_session.query(Invoice).count() == 0
    assert db_session.query(WhatsAppOutbound).count() == 0


@pytest.mark.parametrize("phone", ["000", "not a phone", "00000000000000000000"])
def test_invalid_phone_does_not_save_or_charge(db_session, web_delivery, phone):
    _, client, _ = web_delivery
    response = create_invoice(client, customer_phone=phone)
    assert response.status_code == 422
    assert db_session.query(Invoice).count() == 0
    assert db_session.query(WhatsAppOutbound).count() == 0


def test_delayed_pdf_and_interrupted_preparation_recover_without_new_invoice(db_session, web_delivery):
    _, client, _ = web_delivery
    response = create_invoice(client)
    invoice = db_session.query(Invoice).one()
    job = db_session.query(WhatsAppOutbound).one()
    invoice.pdf_url = None
    job.state = "sending"
    job.available_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.commit()
    delivery.flush_replies(invoice_id=invoice.id)
    db_session.refresh(job)
    assert job.state == "pending"
    assert job.error == "waiting_for_invoice_pdf"
    assert db_session.query(WhatsAppOutbound).count() == 1
    invoice.pdf_url = "https://example.com/recovered.pdf"
    job.available_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.commit()
    delivery.flush_replies(invoice_id=invoice.id)
    assert db_session.query(WhatsAppOutbound).count() == 2
    assert client.get(f"/invoices/{response.json()['invoice_id']}/whatsapp-delivery").json()["status"] == "test"


def test_crash_after_preparation_reuses_existing_customer_message(db_session, web_delivery):
    _, client, _ = web_delivery
    create_invoice(client)
    job = db_session.query(WhatsAppOutbound).one()
    delivery.flush_replies(invoice_id=job.invoice_id)
    db_session.refresh(job)
    job.state = "sending"
    job.available_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.commit()
    delivery.flush_replies(invoice_id=job.invoice_id)
    assert db_session.query(WhatsAppOutbound).count() == 2


def test_bot_context_keeps_original_identity_and_links_invoice(db_session, web_delivery):
    _, client, _ = web_delivery
    create_invoice(client, customer_phone=None)
    invoice = db_session.query(Invoice).one()
    invoice.pdf_url = "https://example.com/invoice.pdf"
    db_session.add(WhatsAppInbound(key="original", payload={}, sender="2348111000001", business_id="test"))
    db_session.commit()
    service = NotificationService()
    with delivery.message_context("original"):
        assert asyncio.run(service.send_invoice_whatsapp(invoice, "+2348111000002", invoice.pdf_url))
        assert delivery.current_message_key() == "original"
    message = db_session.query(WhatsAppOutbound).one()
    assert message.invoice_id == invoice.id
    assert message.inbound_key == "original"
    assert message.purpose == "invoice.customer"


@pytest.mark.parametrize(
    "state,expected",
    [
        ("pending", "queued"),
        ("sending", "sending"),
        ("sent", "sent"),
        ("delivered", "delivered"),
        ("read", "read"),
        ("failed", "failed"),
        ("uncertain", "uncertain"),
        ("test", "test"),
    ],
)
def test_verified_status_is_separate_from_payment(db_session, web_delivery, state, expected):
    _, client, _ = web_delivery
    response = create_invoice(client)
    invoice = db_session.query(Invoice).one()
    job = db_session.query(WhatsAppOutbound).one()
    job.state = "prepared"
    db_session.add(
        WhatsAppOutbound(
            key="customer",
            invoice_id=invoice.id,
            purpose="invoice.customer",
            payload={"to": "2348111000002"},
            state=state,
            status_at=dt.datetime.now(dt.timezone.utc),
        )
    )
    db_session.commit()
    result = client.get(f"/invoices/{response.json()['invoice_id']}/whatsapp-delivery")
    assert result.status_code == 200
    assert result.json()["status"] == expected
    assert bool(result.json()["confirmed_at"]) == (expected in {"delivered", "read"})
    db_session.refresh(invoice)
    assert invoice.status == "pending"


def test_receipts_confirm_delivery_but_never_confirm_payment(db_session, web_delivery):
    _, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    delivery.flush_replies(invoice_id=invoice.id)
    message = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").one()
    for state in ["sent", "delivered", "read", "sent", "failed"]:
        delivery.reconcile_receipt({"biz_opaque_callback_data": message.key, "id": "wamid.receipt", "status": state})
    db_session.expire_all()
    assert invoice_delivery_evidence(db_session, invoice)["status"] == "read"
    assert invoice.status == "pending"


def test_untracked_historical_invoice_is_not_resent(db_session, web_delivery):
    _, client, _ = web_delivery
    response = create_invoice(client)
    db_session.query(WhatsAppOutbound).delete()
    db_session.commit()
    assert create_invoice(client).json()["delivery_status"]["whatsapp"] == "not_confirmed"
    assert db_session.query(WhatsAppOutbound).count() == 0
    assert (
        client.get(f"/invoices/{response.json()['invoice_id']}/whatsapp-delivery").json()["status"] == "not_confirmed"
    )


def test_delivery_endpoint_requires_owner_or_team_scope(db_session, web_delivery):
    _, client, _ = web_delivery
    response = create_invoice(client)
    path = f"/invoices/{response.json()['invoice_id']}/whatsapp-delivery"
    stranger = User(name="Other seller", phone="+2348111000099")
    db_session.add(stranger)
    db_session.commit()
    app.dependency_overrides[get_current_user_id] = lambda: stranger.id
    assert client.get(path).status_code == 404
    app.dependency_overrides.pop(get_current_user_id)
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("provider_status,expected", [(200, "sent"), (400, "failed"), (500, "uncertain")])
def test_real_transport_keeps_provider_evidence_and_never_resends_ambiguous_result(
    db_session,
    web_delivery,
    monkeypatch,
    provider_status,
    expected,
):
    from app.bot.whatsapp_client import WhatsAppClient

    _, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    monkeypatch.setattr(WhatsAppClient, "_is_test_mode", staticmethod(lambda: False))
    post = Mock(return_value=Mock(status_code=provider_status, json=lambda: {"messages": [{"id": "wamid.provider"}]}))
    monkeypatch.setattr(delivery.requests, "post", post)
    delivery.flush_replies(invoice_id=invoice.id)
    message = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").one()
    assert message.state == expected
    assert post.call_count == 1
    assert post.call_args.kwargs["json"]["type"] == "template"
    assert post.call_args.kwargs["json"]["biz_opaque_callback_data"] == message.key
    assert message.provider_id == ("wamid.provider" if provider_status == 200 else None)
    delivery.flush_replies(invoice_id=invoice.id)
    assert post.call_count == 1
    tickets = db_session.query(SupportTicket).all()
    if expected in {"failed", "uncertain"}:
        assert len(tickets) == 1
        assert tickets[0].owner_user_id == invoice.issuer_id
        assert "invoice notification" in tickets[0].subject
        assert str(invoice.customer.phone) not in tickets[0].message
        assert invoice.pdf_url not in tickets[0].message
    else:
        assert tickets == []


def test_failed_receipts_create_one_safe_owner_ticket(db_session, web_delivery):
    seller, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    delivery.flush_replies(invoice_id=invoice.id)
    message = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").one()
    for _ in range(2):
        delivery.reconcile_receipt({"biz_opaque_callback_data": message.key, "status": "failed"})
    ticket = db_session.query(SupportTicket).one()
    assert ticket.owner_user_id == seller.id
    assert ticket.occurrences == 1
    assert invoice.customer.phone not in ticket.message + ticket.internal_notes
    delivery.reconcile_receipt({"biz_opaque_callback_data": message.key, "status": "read"})
    delivery.reconcile_receipt({"biz_opaque_callback_data": message.key, "status": "failed"})
    assert db_session.query(SupportTicket).count() == 1


@pytest.mark.parametrize(
    ("errors", "note", "explains_number"),
    [
        ([{"code": 131026, "title": "PRIVATE +2348111000002"}], "provider_code=131026", True),
        ([{"code": 131047}], "provider_code=131047", False),
        ([{"code": "+2348111000002"}], None, False),
        ("malformed", None, False),
    ],
)
def test_failed_receipt_ticket_explains_provider_reason(db_session, web_delivery, errors, note, explains_number):
    _, client, _ = web_delivery
    create_invoice(client)
    dispatch = db_session.query(WhatsAppOutbound).filter_by(purpose="invoice.dispatch").one()
    delivery.deliver_reply(dispatch.key)
    db_session.expire_all()
    message = db_session.query(WhatsAppOutbound).filter_by(purpose="invoice.customer").one()

    delivery.reconcile_receipt({"biz_opaque_callback_data": message.key, "status": "failed", "errors": errors})

    ticket = db_session.query(SupportTicket).one()
    assert "code=provider_delivery_failed" in ticket.internal_notes
    assert (note in ticket.internal_notes) if note else ("provider_code" not in ticket.internal_notes)
    assert ("could not deliver" in ticket.message) is explains_number
    assert "8111000002" not in ticket.message + ticket.internal_notes


def test_interrupted_customer_sender_opens_ticket_without_resend(db_session, web_delivery):
    _, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    delivery.flush_replies(invoice_id=invoice.id)
    message = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").one()
    message.state = "sending"
    message.available_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    db_session.commit()
    delivery.flush_replies(invoice_id=invoice.id)
    db_session.refresh(message)
    assert message.state == "uncertain"
    assert db_session.query(SupportTicket).one().owner_user_id == invoice.issuer_id


def test_basic_template_receipt_never_claims_the_pdf_was_delivered(db_session, web_delivery, monkeypatch):
    _, client, _ = web_delivery
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE_PAYMENT", None)
    monkeypatch.setattr(settings, "WHATSAPP_TEMPLATE_INVOICE", "invoice_basic")
    response = create_invoice(client)
    invoice = db_session.query(Invoice).one()
    delivery.flush_replies(invoice_id=invoice.id)
    message = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.customer").one()
    delivery.reconcile_receipt({"biz_opaque_callback_data": message.key, "id": "wamid.basic", "status": "delivered"})
    result = client.get(f"/invoices/{response.json()['invoice_id']}/whatsapp-delivery").json()
    assert result["status"] == "delivered"
    assert result["pdf_awaiting_reply"] is True


def test_receipt_without_identifiers_cannot_match_unsent_messages(db_session, web_delivery, caplog):
    _, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    db_session.add(
        WhatsAppOutbound(
            key="unsent",
            invoice_id=invoice.id,
            purpose="invoice.customer",
            payload={"to": "2348111000002"},
            state="pending",
        )
    )
    db_session.commit()
    delivery.reconcile_receipt({"status": "delivered"})
    db_session.expire_all()
    assert {row.state for row in db_session.query(WhatsAppOutbound)} == {"pending"}
    assert "identifier" in caplog.text


def test_queued_invoice_pdf_is_resigned_immediately_before_provider_send(db_session, web_delivery, monkeypatch):
    from app.bot.whatsapp_client import WhatsAppClient
    from app.services.notification.service import NotificationService
    from app.storage.s3_client import s3_client

    _, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    old_url = "https://bucket.s3.amazonaws.com/invoice.pdf?X-Amz-Signature=expired"
    invoice.pdf_url = old_url
    db_session.commit()
    assert asyncio.run(NotificationService().send_invoice_whatsapp(invoice, "+2348111000002", old_url))
    job = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.purpose == "invoice.dispatch").one()
    job.state = "prepared"
    db_session.commit()
    fresh_url = "https://bucket.s3.amazonaws.com/invoice.pdf?X-Amz-Signature=fresh"
    refresh = Mock(return_value=fresh_url)
    monkeypatch.setattr(s3_client, "refresh_presigned_url", refresh)
    monkeypatch.setattr(WhatsAppClient, "_is_test_mode", staticmethod(lambda: False))
    post = Mock(return_value=Mock(status_code=200, json=lambda: {"messages": [{"id": "wamid.fresh"}]}))
    monkeypatch.setattr(delivery.requests, "post", post)
    delivery.flush_replies(invoice_id=invoice.id)
    refresh.assert_called_once_with(old_url)
    sent = post.call_args.kwargs["json"]
    assert sent["template"]["components"][0]["parameters"][0]["document"]["link"] == fresh_url


@pytest.mark.parametrize("pdf_ready", [True, False])
def test_customer_reply_keeps_pdf_pending_when_document_is_not_queued(db_session, web_delivery, pdf_ready):
    from app.bot.invoice_intent_processor import InvoiceIntentProcessor

    _, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    invoice.whatsapp_delivery_pending = True
    if not pdf_ready:
        invoice.pdf_url = None
    db_session.commit()
    whatsapp = Mock()
    whatsapp.send_document.return_value = False
    processor = InvoiceIntentProcessor(db=db_session, client=whatsapp)
    assert processor.handle_customer_optin("+2348111000002")
    db_session.refresh(invoice)
    assert invoice.whatsapp_delivery_pending is True
    assert invoice.invoice_id in whatsapp.send_text.call_args.args[1]


@pytest.mark.parametrize("invoice_status", ["pending", "paid"])
def test_customer_reply_pdf_is_linked_to_invoice_for_dashboard_receipts(db_session, web_delivery, invoice_status):
    from app.bot.invoice_intent_processor import InvoiceIntentProcessor
    from app.bot.whatsapp_client import WhatsAppClient

    _, client, _ = web_delivery
    create_invoice(client)
    invoice = db_session.query(Invoice).one()
    invoice.whatsapp_delivery_pending = True
    db_session.add(
        WhatsAppInbound(
            key="customer-ok",
            sender="2348111000002",
            business_id="test",
            payload={},
        )
    )
    db_session.commit()
    processor = InvoiceIntentProcessor(db=db_session, client=WhatsAppClient("test-key"))
    invoice.status = invoice_status
    db_session.commit()
    with delivery.message_context("customer-ok"):
        assert processor.handle_customer_optin("+2348111000002")
    message = db_session.query(WhatsAppOutbound).filter(WhatsAppOutbound.inbound_key == "customer-ok").one()
    assert message.invoice_id == invoice.id
    assert message.purpose == "invoice.customer"
    assert message.payload["type"] == "document"


@pytest.mark.parametrize("pdf_state,expected", [("read", "read"), ("delivered", "delivered"), ("pending", "queued")])
def test_actual_pdf_evidence_supersedes_failed_invitation(db_session, web_delivery, pdf_state, expected):
    _, client, _ = web_delivery
    response = create_invoice(client)
    invoice = db_session.query(Invoice).one()
    job = db_session.query(WhatsAppOutbound).one()
    job.state = "failed"
    db_session.add_all(
        [
            WhatsAppOutbound(
                key="invitation",
                invoice_id=invoice.id,
                purpose="invoice.customer",
                payload={"to": "2348111000002", "type": "template", "template": {"components": []}},
                state="failed",
            ),
            WhatsAppOutbound(
                key="pdf",
                invoice_id=invoice.id,
                purpose="invoice.customer",
                payload={"to": "2348111000002", "type": "document", "document": {"link": invoice.pdf_url}},
                state=pdf_state,
            ),
        ]
    )
    db_session.commit()
    result = client.get(f"/invoices/{response.json()['invoice_id']}/whatsapp-delivery")
    assert result.json()["status"] == expected

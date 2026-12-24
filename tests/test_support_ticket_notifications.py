from email.message import Message
from unittest.mock import Mock

import pytest

from app.api import routes_support
from app.api.main import app
from app.api.routes_admin_auth import get_current_admin
from app.bot.message_delivery import message_context
from app.bot.whatsapp_adapter import WhatsAppHandler
from app.core.security import create_access_token
from app.models.admin_models import AdminUser
from app.models.models import User
from app.models.support_models import SupportTicket, TicketPriority
from app.services import support_tickets
from app.services.support_incidents import record_incident

SUPPORT_INBOX = "support-queue@example.com"


@pytest.fixture
def email_transport(monkeypatch):
    monkeypatch.setattr(support_tickets.settings, "SUPPORT_EMAIL", SUPPORT_INBOX)
    monkeypatch.setattr(support_tickets, "email_is_configured", lambda: True)
    transport = Mock(return_value=True)
    monkeypatch.setattr(support_tickets, "send_email_message", transport)
    return transport


def email_body(message: Message) -> str:
    return message.get_payload(decode=True).decode("utf-8")


def test_contact_notifies_both_even_if_support_send_fails(client, db_session, email_transport):
    email_transport.side_effect = [RuntimeError("mail provider failed"), True]
    response = client.post("/support/contact", json={
        "name": "A Customer",
        "email": "customer@example.com",
        "category": "billing",
        "subject": "Billing question",
        "message": "Can you help me with a payment?",
    })

    assert response.status_code == 200
    ticket_id = response.json()["ticket_id"]
    assert db_session.get(SupportTicket, ticket_id) is not None
    alert, confirmation = (call.args[0] for call in email_transport.call_args_list)
    assert alert["To"] == SUPPORT_INBOX
    assert alert["Reply-To"] == "customer@example.com"
    assert f"https://support.suoops.com/admin/tickets/{ticket_id}" in email_body(alert)
    assert confirmation["To"] == "customer@example.com"
    assert f"#{ticket_id}" in email_body(confirmation)
    assert "Can you help me with a payment?" in email_body(confirmation)


def test_authenticated_ticket_notifies_only_once(client, db_session, email_transport):
    user = User(name="Customer", email="customer@example.com")
    db_session.add(user)
    db_session.commit()
    headers = {"Authorization": f"Bearer {create_access_token(str(user.id))}"}
    payload = {"subject": "Account question", "message": "How do I update my settings?"}

    first = client.post("/support/tickets", headers=headers, json=payload)
    retry = client.post("/support/tickets", headers=headers, json=payload)
    assert first.status_code == retry.status_code == 201
    reference = first.json()["reference"]
    assert retry.json()["reference"] == reference
    alert, confirmation = (call.args[0] for call in email_transport.call_args_list)
    assert [alert["To"], confirmation["To"]] == [SUPPORT_INBOX, user.email]
    assert reference in email_body(confirmation)


@pytest.mark.parametrize("email", ["customer@example.com", None, "invalid-email"])
def test_whatsapp_error_notifies_once_per_message(db_session, email_transport, email):
    phone = "+2348012345678"
    db_session.add(User(name="A Customer", phone=phone, phone_verified=True, email=email))
    db_session.commit()
    handler = WhatsAppHandler(Mock(), Mock(), db_session)

    with message_context("private-message-key"):
        reference = handler._auto_create_support_ticket(phone)
        assert handler._auto_create_support_ticket(phone) == reference

    ticket = db_session.query(SupportTicket).one()
    assert reference == f"BOT-{ticket.id}"
    assert ticket.priority == TicketPriority.HIGH
    messages = [call.args[0] for call in email_transport.call_args_list]
    assert [message["To"] for message in messages] == [
        SUPPORT_INBOX, *([email] if email == "customer@example.com" else []),
    ]
    for message in messages:
        assert reference in email_body(message)
        assert phone not in email_body(message)
        assert "private-message-key" not in email_body(message)


def test_web_incident_notifies_only_after_commit_without_private_details(db_session, email_transport):
    user = User(name="Customer", email="customer@example.com")
    db_session.add(user)
    db_session.commit()
    correlation = "1" * 32

    def after_commit(_):
        assert not db_session.in_transaction()
        return True

    email_transport.side_effect = after_commit
    params = dict(
        user_id=user.id, source="delivery_error", location="/dashboard/invoices/private-path?token=secret",
        correlation_id=correlation, delivery_code="provider_outcome_unknown", channel="whatsapp",
    )
    first = record_incident(db_session, **params)
    retry = record_incident(db_session, **params)
    assert first.id == retry.id
    assert retry.occurrences == 2
    alert, confirmation = (call.args[0] for call in email_transport.call_args_list)
    assert [alert["To"], confirmation["To"]] == [SUPPORT_INBOX, user.email]
    for email in (alert, confirmation):
        body = email_body(email)
        assert f"WEB-{first.id}" in body
        assert all(private not in body for private in (correlation, "private-path", "secret", params["delivery_code"]))


def test_failed_commit_does_not_send_emails(db_session, email_transport, monkeypatch):
    ticket = SupportTicket(name="Customer", email="customer@example.com", subject="Question", message="Need help")
    with monkeypatch.context() as patch:
        patch.setattr(db_session, "commit", Mock(side_effect=RuntimeError("commit failed")))
        with pytest.raises(RuntimeError, match="commit failed"):
            support_tickets.persist_new_ticket(db_session, ticket, reference_prefix="#")
    db_session.rollback()
    assert db_session.query(SupportTicket).count() == 0
    email_transport.assert_not_called()


@pytest.fixture
def admin_ticket(client, db_session, monkeypatch):
    ticket = SupportTicket(name="Customer", email="customer@example.com", subject="Help", message="Stuck")
    db_session.add(ticket)
    db_session.commit()
    send = Mock(return_value=True)
    monkeypatch.setattr(routes_support, "_send_ticket_response_email", send)
    app.dependency_overrides[get_current_admin] = lambda: AdminUser(id=1, name="Support")
    yield lambda **changes: client.patch(f"/support/admin/tickets/{ticket.id}", json=changes).json(), send
    app.dependency_overrides.pop(get_current_admin, None)


def test_saving_other_edits_never_resends_the_response(admin_ticket):
    save, send = admin_ticket
    first = save(status="open", response="Check the number.")
    assert first["status"] == "resolved"

    edited = save(status="in_progress", response="Check the number.", internal_notes="Called customer")
    assert send.call_count == 1
    assert (edited["status"], edited["internal_notes"]) == ("in_progress", "Called customer")
    assert edited["responded_at"] == first["responded_at"]

    save(response="Here is an update.")
    assert send.call_count == 2


def test_failed_response_email_can_be_retried(admin_ticket):
    save, send = admin_ticket
    send.return_value = False
    assert save(response="Check the number.")["responded_at"] is None
    send.return_value = True
    assert save(response="Check the number.")["responded_at"] is not None
    assert send.call_count == 2

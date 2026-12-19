import runpy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app.core.config import settings
from app.core.errors import register_error_handlers
from app.core.security import create_access_token
from app.models.models import User
from app.models.schemas.web_assistant import WebAssistantQuestion
from app.models.support_models import SupportTicket, TicketStatus
from app.services.ai.gateway import AIProviderError
from app.services.ai.web_assistant import SupportSelection, WebAssistantService
from app.services.support_incidents import record_incident, safe_location


@pytest.fixture
def customer(db_session):
    user = User(name="Support Customer", email="support-customer@example.com", phone="+2348012345088")
    db_session.add(user)
    db_session.commit()
    return user


def headers(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id))}"}


def test_private_tickets_require_auth_and_never_claim_public_email(client, db_session, customer):
    db_session.add(SupportTicket(
        name="Public", email=customer.email, subject="Public request", message="Not account-linked",
        internal_notes="PRIVATE",
    ))
    db_session.commit()
    assert client.get("/support/tickets").status_code == 401
    result = client.post("/support/tickets", headers=headers(customer), json={"subject": "Help", "message": "Stuck"})
    assert result.status_code == 201
    assert result.json()["reference"].startswith("WEB-")
    assert "internal_notes" not in result.json()
    tickets = client.get("/support/tickets", headers=headers(customer)).json()
    assert len(tickets) == 1
    assert tickets[0]["subject"] == "Help"


def test_owner_only_followup_and_retry_dedup(client, db_session, customer):
    auth = headers(customer)
    payload = {"subject": "Help", "message": "An issue"}
    first = client.post("/support/tickets", headers=auth, json=payload).json()
    second = client.post("/support/tickets", headers=auth, json=payload).json()
    assert first["id"] == second["id"]
    other = User(name="Other", email="support-other@example.test", phone="+2348012345089")
    db_session.add(other)
    db_session.commit()
    path = f"/support/tickets/{first['id']}/details"
    assert client.post(path, headers=headers(other), json={"message": "intrusion"}).status_code == 404
    assert client.get("/support/tickets", headers=headers(other)).json() == []
    added = client.post(path, headers=auth, json={"message": "Steps to reproduce"})
    repeated = client.post(path, headers=auth, json={"message": "Steps to reproduce"})
    assert added.status_code == 200
    assert repeated.json()["message"].count("Steps to reproduce") == 1
    assert client.post("/support/tickets", headers=auth, json={"subject": " ", "message": " "}).status_code == 422


def test_incident_dedup_sanitization_and_resolved_ticket(db_session, customer):
    first = record_incident(
        db_session, user_id=customer.id, source="web_error",
        location="/dashboard/invoices/customer-secret?token=secret", correlation_id="bad-secret",
    )
    second = record_incident(
        db_session, user_id=customer.id, source="web_error", location="/dashboard/invoices/another-id",
    )
    assert first.id == second.id
    assert second.occurrences == 2
    assert "secret" not in first.message + first.internal_notes
    assert first.correlation_id is None
    first.status = TicketStatus.RESOLVED
    db_session.commit()
    assert record_incident(
        db_session, user_id=customer.id, source="web_error", location="/dashboard/invoices",
    ).id != first.id
    assert safe_location("https://evil.example/?token=secret") == "/dashboard"


def test_daily_cap_and_unauthenticated_report_noise(client, db_session, customer):
    assert client.post("/support/incidents", json={}).status_code == 401
    invalid = client.post("/support/incidents", headers=headers(customer), json={"source": "validation"})
    assert invalid.status_code == 422
    for location in ("invoices", "settings", "billing", "inventory", "collections"):
        assert record_incident(
            db_session, user_id=customer.id, source="web_error", location=f"/dashboard/{location}",
        )
    assert record_incident(
        db_session, user_id=customer.id, source="api_error", location="/dashboard",
    ) is None
    assert record_incident(
        db_session, user_id=customer.id, source="web_error", location="/dashboard/invoices",
    ).occurrences == 2


def test_http_noise_and_safe_server_reference(monkeypatch, customer):
    app = register_error_handlers(FastAPI())

    @app.get("/invoices/{invoice_id}")
    def fail(invoice_id: str, status: int = 503):
        raise HTTPException(status, "password=secret raw provider error")

    capture = MagicMock(return_value="WEB-42")
    monkeypatch.setattr("app.services.support_incidents.capture_incident", capture)
    with TestClient(app, raise_server_exceptions=False) as http:
        assert http.get("/invoices/private?status=422", headers=headers(customer)).status_code == 422
        capture.assert_not_called()
        public = http.get("/invoices/private").json()
        assert public["support_reference"] is None
        capture.assert_not_called()
        response = http.get("/invoices/private?token=secret", headers=headers(customer))
        assert response.status_code == 503
        assert response.json()["support_reference"] == "WEB-42"
        assert "secret" not in response.text
        assert capture.call_args.kwargs["location"] == "/dashboard/invoices"
        assert len(capture.call_args.kwargs["correlation_id"]) == 32


@pytest.mark.asyncio
async def test_known_payment_issue_no_provider_and_wallet_context_is_private(db_session, customer, monkeypatch):
    monkeypatch.setattr(settings, "AI_ENABLED", True)
    gateway = MagicMock()
    gateway.generate_structured = AsyncMock()
    service = WebAssistantService(db_session, gateway=gateway)
    answer = await service.ask(
        WebAssistantQuestion(message="I was charged but not credited"),
        actor_user_id=customer.id, data_owner_id=customer.id,
    )
    assert "do not pay again" in answer.message
    assert answer.sources
    gateway.generate_structured.assert_not_called()
    own = await service.ask(
        WebAssistantQuestion(message="wallet problem"), actor_user_id=customer.id, data_owner_id=customer.id,
    )
    assert "current recorded wallet balance" in own.message
    member = await service.ask(
        WebAssistantQuestion(message="wallet problem"), actor_user_id=customer.id, data_owner_id=999,
    )
    assert "current recorded wallet balance" not in member.message


@pytest.mark.asyncio
async def test_unknown_provider_failure_and_opt_out_escalation(db_session, customer, monkeypatch):
    monkeypatch.setattr(settings, "AI_ENABLED", True)
    gateway = MagicMock()
    gateway.generate_structured = AsyncMock(return_value=SupportSelection(article_id="unknown"))
    service = WebAssistantService(db_session, gateway=gateway)
    args = {"actor_user_id": customer.id, "data_owner_id": customer.id}
    answer = await service.ask(WebAssistantQuestion(message="Strange sync issue"), **args)
    assert answer.support_reference
    assert "cannot confidently resolve" in answer.message
    assert "Strange sync" not in db_session.get(SupportTicket, int(answer.support_reference[4:])).message
    gateway.generate_structured = AsyncMock(side_effect=AIProviderError("secret provider failure"))
    failed = await service.ask(WebAssistantQuestion(message="Strange sync issue"), **args)
    assert failed.support_reference
    assert "secret" not in failed.model_dump_json()
    gateway.generate_structured.reset_mock()
    opted_out = await service.ask(WebAssistantQuestion(message="Strange sync issue", allow_ai=False), **args)
    gateway.generate_structured.assert_not_called()
    assert opted_out.support_reference == answer.support_reference


def test_reporter_failure_never_recurses_or_claims_success(client, monkeypatch, customer):
    monkeypatch.setattr(
        "app.api.routes_support_customer.record_incident", MagicMock(side_effect=RuntimeError("private secret")),
    )
    capture = MagicMock()
    monkeypatch.setattr("app.services.support_incidents.capture_incident", capture)
    with TestClient(client.app, raise_server_exceptions=False) as http:
        response = http.post("/support/incidents", headers=headers(customer), json={})
    assert response.status_code == 500
    assert response.json()["support_reference"] is None
    assert response.json()["reporting_status"] == "unavailable"
    assert "secret" not in response.text
    capture.assert_not_called()


def test_public_retry_dedup_without_claiming_private_ownership(client, db_session, customer, monkeypatch):
    send = MagicMock()
    monkeypatch.setattr("app.services.support_tickets.send_email_message", send)
    monkeypatch.setattr("app.services.support_tickets.email_is_configured", lambda: True)
    payload = {
        "name": "Public Customer", "email": customer.email,
        "category": "technical", "subject": "Login issue", "message": "Safe reproduction",
    }
    one = client.post("/support/contact", json=payload)
    two = client.post("/support/contact", json=payload)
    assert one.status_code == two.status_code == 200
    assert one.json()["ticket_id"] == two.json()["ticket_id"]
    assert send.call_count == 2
    assert client.get("/support/tickets", headers=headers(customer)).json() == []


def test_rate_limited_reports_dont_create_duplicates(client, db_session, customer):
    auth = headers(customer)
    for _ in range(5):
        assert client.post("/support/incidents", headers=auth, json={}).status_code == 200
    assert client.post("/support/incidents", headers=auth, json={}).status_code == 429
    assert db_session.query(SupportTicket).count() == 1


def test_support_migration_preserves_existing_tickets():
    migration = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "alembic/versions/20261208_smart_support.py")
    )
    assert migration["down_revision"] == "20261208_invoice_delivery"
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE support_tickets (id INTEGER PRIMARY KEY)"))
        connection.execute(text("INSERT INTO support_tickets (id) VALUES (7)"))
        migration["upgrade"].__globals__["op"] = Operations(MigrationContext.configure(connection))
        migration["upgrade"]()
        row = connection.execute(text("SELECT owner_user_id, occurrences FROM support_tickets WHERE id = 7")).one()
        assert row == (None, 1)
        assert "fingerprint" in {column["name"] for column in inspect(connection).get_columns("support_tickets")}
        connection.execute(text("UPDATE support_tickets SET owner_user_id = 1 WHERE id = 7"))
        with pytest.raises(RuntimeError, match="Archive account-linked"):
            migration["downgrade"]()
        assert "owner_user_id" in {column["name"] for column in inspect(connection).get_columns("support_tickets")}
        connection.execute(text("UPDATE support_tickets SET owner_user_id = NULL WHERE id = 7"))
        migration["downgrade"]()
        assert [column["name"] for column in inspect(connection).get_columns("support_tickets")] == ["id"]
    engine.dispose()

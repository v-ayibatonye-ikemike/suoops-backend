"""Dashboard interpretation is a deterministic, read-only review operation."""

from decimal import Decimal
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from app.bot.whatsapp_client import WhatsAppClient
from app.core.security import create_access_token
from app.models.models import Customer, Invoice
from app.models.schemas.invoice_interpretation import InvoiceInterpretIn
from app.services.invoice_interpretation import interpret_invoice

URL = "/invoices/interpret"


@pytest.fixture
def auth_headers():
    return {"Authorization": f"Bearer {create_access_token('123')}"}


def test_requires_authentication(client):
    assert client.post(URL, json={"text": "Invoice Ada 6000 shirts"}).status_code == 401
    assert client.post(
        URL, json={"text": "Invoice Ada 6000 shirts"}, headers={"Authorization": "Bearer invalid"}
    ).status_code == 401


def test_interpretation_is_rate_limited_without_creating_invoices(client, auth_headers, db_session):
    for _ in range(30):
        response = client.post(URL, headers=auth_headers, json={"text": "Invoice Ada 4 shirts for 6000"})
        assert response.status_code == 200
    assert client.post(URL, headers=auth_headers, json={"text": "Invoice Ada"}).status_code == 429
    assert db_session.query(Invoice).count() == 0
    assert db_session.query(Customer).count() == 0


def test_repeated_interpretation_has_no_business_or_delivery_side_effects(
    client, auth_headers, db_session, monkeypatch,
):
    counts = (db_session.query(Invoice).count(), db_session.query(Customer).count())
    write = Mock(side_effect=AssertionError("Interpretation must not write business state"))
    send = Mock(side_effect=AssertionError("Interpretation must not send messages"))
    for operation in ("add", "add_all", "commit", "delete", "flush"):
        monkeypatch.setattr(Session, operation, write)
    monkeypatch.setattr(WhatsAppClient, "send_text", send)
    payload = {"text": "Invoice Mr Tonye 08162088344, 6000 shirts4", "choices": {"0": "total"}}
    first = client.post(URL, headers=auth_headers, json=payload)
    second = client.post(URL, headers=auth_headers, json=payload)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["draft"]["total"] == "6000"
    write.assert_not_called()
    send.assert_not_called()
    # Restore the session methods before querying/fixture cleanup.
    monkeypatch.undo()
    assert (db_session.query(Invoice).count(), db_session.query(Customer).count()) == counts


@pytest.mark.parametrize(
    ("text", "quantity", "price", "total"),
    [
        ("Invoice Ada 4 shirts at 6000 each", 4, "6000", "24000"),
        ("Invoice Ada 4 shirts for 6000", 4, "1500", "6000"),
        ("Invoice Ada 6000 for shirts4", 4, "1500", "6000"),
        ("Please create an invoice for Ada, four shirts at six thousand each", 4, "6000", "24000"),
        ("Ada\n4 shirts @ ₦6,000.50 each", 4, "6000.50", "24002.00"),
        ("Invoice Ada 4 shirts at 6000 total 24000", 4, "6000", "24000"),
        ("Invoice Ada 2 shirts at 0.10 each", 2, "0.10", "0.20"),
    ],
)
def test_whatsapp_examples_are_exact_and_serializable(client, auth_headers, text, quantity, price, total):
    response = client.post(URL, headers=auth_headers, json={"text": text})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ambiguities"] == []
    assert body["draft"]["lines"] == [
        {"description": "Shirts", "quantity": quantity, "unit_price": price, "line_total": total}
    ]
    assert body["draft"]["total"] == total


def test_multiple_ambiguities_use_stable_line_indices_with_clear_lines():
    text = "Invoice Ada, 2 hats at 0.10 each; 6000 shirts4; 1200 shoes3"
    result = interpret_invoice(InvoiceInterpretIn(text=text))
    assert result.draft.total is None
    assert [item.line_index for item in result.ambiguities] == [1, 2]
    assert result.ambiguities[0].options[0].unit_price == Decimal("1500")
    assert result.ambiguities[0].options[1].line_total == Decimal("24000")
    partial = interpret_invoice(InvoiceInterpretIn(text=text, choices={"1": "total"}))
    assert [item.line_index for item in partial.ambiguities] == [2]
    assert partial.draft.lines[1].unit_price == Decimal("1500")
    assert partial.draft.total is None
    resolved = interpret_invoice(InvoiceInterpretIn(text=text, choices={"1": "total", "2": "each"}))
    assert resolved.ambiguities == []
    assert resolved.draft.total == Decimal("9600.20")


def test_ambiguous_indivisible_total_is_not_silently_rounded(client, auth_headers):
    payload = {"text": "6000 shirts7"}
    response = client.post(URL, headers=auth_headers, json=payload)
    assert response.status_code == 200
    body = response.json()
    assert body["draft"]["customer_name"] is None
    assert body["draft"]["lines"][0]["unit_price"] is None
    total, each = body["ambiguities"][0]["options"]
    assert total["unit_price"] is None
    assert "split evenly" in total["unavailable_reason"]
    assert each["line_total"] == "42000"
    rejected = client.post(URL, headers=auth_headers, json={**payload, "choices": {"0": "total"}})
    assert rejected.status_code == 422
    assert "split evenly" in rejected.json()["detail"]
    accepted = client.post(URL, headers=auth_headers, json={**payload, "choices": {"0": "each"}})
    assert accepted.json()["draft"]["total"] == "42000"


@pytest.mark.parametrize(
    "text",
    [
        "Invoice Ada, 4 shirts for 6000.01",
        "Invoice Ada, 4 shirts at 6000 total 20000",
        "Invoice Ada, 2 shirts at 6000; total 6000",
        "Invoice Ada, shirts qty 0 at 6000",
        "Invoice Ada, 4 shirts at -6000",
        "Invoice Ada, shirts 6000.001",
        "Invoice Ada, shirts 99999999999",
    ],
)
def test_conflicting_invalid_and_indivisible_values_are_rejected(client, auth_headers, text):
    response = client.post(URL, headers=auth_headers, json={"text": text})
    assert response.status_code == 422, response.text
    assert isinstance(response.json()["detail"], str)


@pytest.mark.parametrize("text,missing", [
    ("Invoice Ada", ["lines.0.description", "lines.0.unit_price"]),
    ("4 shirts", ["customer_name", "lines.0.unit_price"]),
    ("Invoice Ada 6000", ["lines.0.description"]),
])
def test_missing_details_remain_partial(text, missing):
    result = interpret_invoice(InvoiceInterpretIn(text=text))
    assert result.missing_fields == missing
    assert any("missing" in guidance for guidance in result.guidance)


def test_contacts_and_due_date_are_reviewable():
    result = interpret_invoice(InvoiceInterpretIn(
        text="Invoice Ada 08162088344 ada@example.test, 4 shirts for 6000 due tomorrow",
    ))
    assert result.draft.customer_name == "Ada"
    assert result.draft.customer_phone == "+2348162088344"
    assert result.draft.customer_email == "ada@example.test"
    assert result.draft.due_date is not None


@pytest.mark.parametrize("currency,text", [
    ("NGN", "Invoice Ada $50 shirts"),
    ("USD", "Invoice Ada NGN 5000 shirts"),
    ("USD", "Invoice Ada N5000 shirts"),
    ("NGN", "Invoice Ada 5000 naira shirts and $50 shoes"),
])
def test_currency_mismatch_requires_explicit_form_correction(client, auth_headers, currency, text):
    response = client.post(URL, headers=auth_headers, json={"text": text, "currency": currency})
    assert response.status_code == 422
    assert "currency" in response.json()["detail"]


def test_usd_small_amounts_use_the_selected_currency():
    result = interpret_invoice(InvoiceInterpretIn(text="Invoice Ada 2 shirts at $0.01 each", currency="USD"))
    assert result.draft.total == Decimal("0.02")
    assert result.draft.currency == "USD"


@pytest.mark.parametrize("payload", [
    {"text": ""},
    {"text": "   "},
    {"text": "x" * 4001},
    {"text": "Invoice Ada", "currency": "EUR"},
    {"text": "Invoice Ada", "owner_id": 456},
    {"text": "Invoice Ada", "choices": {"0": "each"}},
    {"text": "Invoice Ada 6000 shirts4", "choices": {"0": "guess"}},
])
def test_input_limits_owner_spoofing_and_stale_choices(client, auth_headers, payload):
    assert client.post(URL, headers=auth_headers, json=payload).status_code == 422

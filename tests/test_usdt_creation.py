from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError
from test_invoice_endpoints import _auth_headers, _signup_and_get_token, client

from app.models.schemas.invoice import InvoiceCreate
from app.utils.invoice_money import display_total

PAYLOAD = {
    "currency": "USDT", "amount": 10050, "customer_name": "Example",
    "lines": [{"quantity": 2, "description": "Service", "unit_price": 5025}],
}


@pytest.mark.parametrize("bad", [
    {"amount": 10051}, {"invoice_type": "expense"}, {"amount": 10050.1},
    {"lines": [{"quantity": 4, "description": "Service", "unit_price": 2512.5}]},
    {"amount": 99, "lines": [{"description": "Service", "unit_price": 99}]},
])
def test_invalid_usdt_creation(bad):
    with pytest.raises(ValidationError):
        InvoiceCreate.model_validate({**PAYLOAD, **bad})


@patch("app.workers.tasks.generate_invoice_pdf_async.delay", MagicMock())
def test_usdt_creation(monkeypatch):
    headers = _auth_headers(_signup_and_get_token())
    assert client.post("/invoices/", json=PAYLOAD, headers=headers).status_code == 403
    monkeypatch.setattr("app.services.bitnob_checkout.available", lambda user: True)
    assert client.get("/users/me", headers=headers).json()["usdt_invoice_enabled"] is True
    result = client.post("/invoices/", json=PAYLOAD, headers=headers)
    assert result.status_code == 200, result.text
    invoice = result.json()
    assert invoice["currency"] == "USDT" and invoice["status"] == "pending"
    assert display_total(InvoiceCreate.model_validate(PAYLOAD)) == "USDT 100.50"
    url = f"/public/invoices/{invoice['invoice_id']}"
    public = client.get(url).json()
    assert public["currency"] == "USDT" and Decimal(str(public["amount"])) == 10050
    assert public["online_only"] and public["usdt_checkout_available"]
    assert not public["account_number"] and not public["online_payments_enabled"]
    assert client.post(url + "/confirm-transfer").status_code in {400, 403, 409}

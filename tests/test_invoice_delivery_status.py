from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models.models import Invoice, User
from app.services.notification.service import NotificationService
from app.services.pdf_service import PDFService
from app.workers.tasks import generate_invoice_pdf_async


@pytest.mark.parametrize(
    "sent,pending,include_phone",
    [
        (True, False, True),
        (False, False, True),
        (True, True, True),
        (False, False, False),
    ],
)
def test_web_invoice_reports_whatsapp_outcome_without_losing_saved_invoice(
    db_session,
    monkeypatch,
    sent,
    pending,
    include_phone,
):
    seller = User(
        name="Delivery seller",
        phone="+2348111000001",
        bank_name="Test bank",
        account_number="0123456789",
        wallet_balance_kobo=100000,
    )
    db_session.add(seller)
    db_session.commit()
    monkeypatch.setattr(PDFService, "generate_invoice_pdf", lambda *args, **kwargs: "https://example.com/invoice.pdf")
    monkeypatch.setattr(generate_invoice_pdf_async, "delay", Mock())

    async def send(**kwargs):
        kwargs["invoice"].whatsapp_delivery_pending = pending
        return {"email": False, "whatsapp": sent}

    notify = AsyncMock(side_effect=send)
    monkeypatch.setattr(NotificationService, "send_invoice_notification", notify)
    app.dependency_overrides[get_current_user_id] = lambda: seller.id
    try:
        response = TestClient(app).post(
            "/invoices/",
            json={
                "customer_name": "Buyer",
                "customer_phone": "+2348111000002" if include_phone else None,
                "amount": 10000,
                "lines": [{"description": "Cake", "quantity": 1, "unit_price": 10000}],
            },
        )
        assert response.status_code == 200, response.text
        outcome = "queued" if include_phone else "not_requested"
        assert response.json()["delivery_status"] == {"email": "not_requested", "whatsapp": outcome}
        assert db_session.query(Invoice).filter(Invoice.issuer_id == seller.id).count() == 1
        if include_phone:
            notify.assert_awaited_once()
            assert notify.call_args.kwargs["customer_phone"] is None
        else:
            notify.assert_not_awaited()
    finally:
        app.dependency_overrides.pop(get_current_user_id, None)

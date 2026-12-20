from decimal import Decimal

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.models import models
from app.services.invoice_service import build_invoice_service
from tests.test_storefront_checkout_safety import manual_store as manual_store


def _invoice(db, owner, product=None, amount=15000):
    line = {"description": "Order", "quantity": 1, "unit_price": amount}
    if product is not None:
        line["product_id"] = product.id
    return build_invoice_service(db).create_invoice(owner.id, {
        "invoice_type": "revenue", "amount": amount, "currency": "NGN", "customer_name": "Ada",
        "customer_email": "ada@example.com", "lines": [line],
    })


def test_part_payments_build_up_to_a_paid_invoice_and_move_stock_once(client, db_session, request):
    owner, product, _, _ = request.getfixturevalue("manual_store")
    product.selling_price = Decimal("15000")
    db_session.commit()
    invoice = _invoice(db_session, owner, product)
    path = f"/invoices/{invoice.invoice_id}/payments"

    first = client.post(path, json={"amount": "5000", "note": "First transfer"})
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "pending"
    assert Decimal(first.json()["amount_paid"]) == 5000 and Decimal(first.json()["balance_due"]) == 10000
    public = client.get(f"/public/invoices/{invoice.invoice_id}").json()
    assert public["balance_due"] and public["amount_paid"]
    db_session.refresh(product)
    assert product.quantity_in_stock == 2

    too_much = client.post(path, json={"amount": "10000.01"})
    assert too_much.status_code == 400 and "10,000.00 still due" in too_much.json()["detail"]
    final = client.post(path, json={"amount": "10000"}).json()
    assert final["status"] == "paid" and Decimal(final["balance_due"]) == 0
    assert [Decimal(p["amount"]) for p in client.get(path).json()] == [5000, 10000]
    db_session.refresh(product)
    assert product.quantity_in_stock == 1
    payment_id = client.get(path).json()[0]["id"]
    assert client.delete(f"{path}/{payment_id}").status_code == 400
    assert client.post(path, json={"amount": "1"}).status_code == 400


def test_removing_a_part_payment_restores_the_balance(client, db_session, request):
    owner, _, _, _ = request.getfixturevalue("manual_store")
    invoice = _invoice(db_session, owner)
    path = f"/invoices/{invoice.invoice_id}/payments"
    client.post(path, json={"amount": "4000"})
    payment_id = client.get(path).json()[0]["id"]
    restored = client.delete(f"{path}/{payment_id}").json()
    assert Decimal(restored["amount_paid"]) == 0 and Decimal(restored["balance_due"]) == 15000
    assert client.get(path).json() == []


def test_the_same_bank_line_cannot_be_recorded_twice(client, db_session, request):
    owner, _, _, _ = request.getfixturevalue("manual_store")
    first, second = _invoice(db_session, owner), _invoice(db_session, owner, amount=9000)
    line = "20/12/2026  TRF FROM ADEBAYO O/SUO-0001  NIP/000013261220101533  5,000.00 CR"
    recorded = client.post(f"/invoices/{first.invoice_id}/payments", json={"amount": "5000", "source_text": line})
    assert recorded.status_code == 200
    again = client.post(
        f"/invoices/{second.invoice_id}/payments", json={"amount": "5000", "source_text": f"  {line.lower()} "},
    )
    assert again.status_code == 400 and "already recorded" in again.json()["detail"]


def test_online_and_other_businesses_invoices_reject_part_payments(client, db_session, request, monkeypatch):
    owner, _, _, _ = request.getfixturevalue("manual_store")
    invoice = _invoice(db_session, owner)
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        assert client.post(f"/invoices/{invoice.invoice_id}/payments", json={"amount": "100"}).status_code == 404
    invoice.online_fee_kobo = 15000
    db_session.commit()
    rejected = client.post(f"/invoices/{invoice.invoice_id}/payments", json={"amount": "100"})
    assert rejected.status_code == 400 and "online checkout" in rejected.json()["detail"]


def test_customer_reminders_ask_for_the_balance(db_session, request):
    from app.workers.tasks.messaging_tasks import _format_customer_reminder

    owner, _, _, _ = request.getfixturevalue("manual_store")
    invoice = _invoice(db_session, owner)
    invoice.amount_paid = Decimal("6000")
    db_session.commit()
    message = _format_customer_reminder(invoice, "customer_manual", "Biz")
    assert "9,000" in message and "15,000" not in message
    assert db_session.get(models.Invoice, invoice.id).balance_due == Decimal("9000")

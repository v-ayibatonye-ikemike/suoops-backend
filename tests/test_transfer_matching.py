from decimal import Decimal

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.services.invoice_service import build_invoice_service
from tests.test_storefront_checkout_safety import manual_store as manual_store


def _invoice(db, owner, name, amount):
    return build_invoice_service(db).create_invoice(owner.id, {
        "invoice_type": "revenue", "amount": amount, "currency": "NGN", "customer_name": name,
        "customer_email": f"{name.split()[0].lower()}@example.com",
        "lines": [{"description": "Order", "quantity": 1, "unit_price": amount}],
    })


def test_pasted_credits_match_by_reference_amount_and_name(client, db_session, request, monkeypatch):
    owner, _, _, _ = request.getfixturevalue("manual_store")
    ada = _invoice(db_session, owner, "Ada Obi", 15000)
    chioma = _invoice(db_session, owner, "Chioma Nwosu", 7250)
    bola, tunde = _invoice(db_session, owner, "Bola Ade", 5000), _invoice(db_session, owner, "Tunde Bello", 5000)
    text = f"""Amt:NGN15,000.00 CR
Desc:TRF FROM SOMEONE ELSE/{ada.payment_reference}
Bal:NGN230,450.10

19 Dec  NIP TRANSFER FROM CHIOMA NWOSU  ₦7,250.00
19 Dec  TRF FROM K. EZE  ₦5,000.00
19 Dec  TRF FROM TUNDE BELLO  ₦3,000.00
19 Dec  CARD SHOPRITE  -₦4,500.00
19 Dec  TRF FROM STRANGER  ₦999.00"""
    result = client.post("/invoices/match-transfers", json={"text": text}).json()
    credits = result["credits"]
    assert [(c["amount"], c["status"], c["confidence"]) for c in credits] == [
        ("15000.00", "matched", "reference"), ("7250.00", "matched", "amount_name"),
        ("5000.00", "choose", None), ("3000.00", "choose", "part_payment"), ("999.00", "unmatched", None),
    ]
    assert credits[0]["match"]["invoice_id"] == ada.invoice_id
    assert credits[1]["match"]["invoice_id"] == chioma.invoice_id
    assert {c["invoice_id"] for c in credits[2]["candidates"]} == {bola.invoice_id, tunde.invoice_id}
    assert [c["invoice_id"] for c in credits[3]["candidates"]] == [tunde.invoice_id]
    assert result["unpaid"] == {"count": 4, "total": "32250.00"}

    recorded = client.post(f"/invoices/{ada.invoice_id}/payments", json={
        "amount": credits[0]["amount"], "source_text": credits[0]["text"],
    })
    assert recorded.json()["status"] == "paid"
    again = client.post("/invoices/match-transfers", json={"text": text}).json()
    assert again["credits"][0]["status"] == "recorded" and again["unpaid"]["count"] == 3

    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        foreign = client.post("/invoices/match-transfers", json={"text": text}).json()
        assert {c["status"] for c in foreign["credits"]} == {"unmatched"} and foreign["unpaid"]["count"] == 0


def test_csv_statements_skip_debits(client, db_session, request):
    owner, _, _, _ = request.getfixturevalue("manual_store")
    invoice = _invoice(db_session, owner, "Ada Obi", 15000)
    statement = f"""Date,Narration,Debit,Credit,Balance
20/12/2026,TRF FROM ADA OBI {invoice.payment_reference},,"15,000.00",230450.10
20/12/2026,POS SHOPRITE,4500.00,,215450.10"""
    credits = client.post("/invoices/match-transfers", json={"text": statement}).json()["credits"]
    assert len(credits) == 1 and Decimal(credits[0]["amount"]) == 15000
    assert credits[0]["match"]["invoice_id"] == invoice.invoice_id

from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.services.invoice_service import build_invoice_service
from app.utils.payment_reference import candidate_invoice_pks, encode
from tests.test_storefront_checkout_safety import manual_store as manual_store


def test_references_are_short_and_survive_how_people_type_them():
    assert encode(1) == "SUO-0001" and encode(1042) == "SUO-010J"
    for typed in ("SUO-010J", "suo 010j", "TRF FROM ADEBAYO O/SUO010J/NIP", "SUO-O10J", "pay SUO.010J thanks"):
        assert candidate_invoice_pks(typed) == [1042], typed
    assert candidate_invoice_pks("SUO-010Jx") == [1042, 33373]
    assert candidate_invoice_pks("SUOPS order") == [] and candidate_invoice_pks(None) == []


def test_sellers_find_invoices_from_bank_narrations(client, db_session, request, monkeypatch):
    owner, _, _, _ = request.getfixturevalue("manual_store")
    invoices = [
        build_invoice_service(db_session).create_invoice(owner.id, {
            "invoice_type": "revenue", "amount": 15000, "currency": "NGN", "customer_name": name,
            "lines": [{"description": "Order", "quantity": 1, "unit_price": 15000}],
        })
        for name in ("Ada", "Bola")
    ]
    target = invoices[1]
    assert client.get(f"/public/invoices/{target.invoice_id}").json()["payment_reference"] == target.payment_reference
    detail = client.get(f"/invoices/{target.invoice_id}").json()
    assert detail["payment_reference"] == target.payment_reference

    narration = f"TRF FROM ADEBAYO O/{target.payment_reference.lower().replace('-', ' ')}/NIP 0123"
    found = client.get("/invoices/", params={"search": narration}).json()
    assert [item["invoice_id"] for item in found["items"]] == [target.invoice_id]
    with monkeypatch.context() as other:
        other.setitem(app.dependency_overrides, get_data_owner_id, lambda: owner.id + 1)
        assert client.get("/invoices/", params={"search": narration}).json()["items"] == []

import re
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from app.api import routes_expense_verification as routes
from app.api.dependencies import get_data_owner_id
from app.api.main import app
from app.api.routes_auth import get_current_user_id
from app.models.models import Invoice, User
from app.services.invoice_service import build_invoice_service
from app.services.tax_reporting.computations import compute_expenses_by_date_range

EMAIL = "orders@example.com"
IMAGE = b"\xff\xd8\xfftest"


@pytest.fixture
def client(db_session, monkeypatch):
    owner = User(name="Owner", phone="+2348112233445", email="owner@gmail.com")
    db_session.add(owner)
    db_session.commit()
    owner_id = owner.id
    for dep in (get_current_user_id, get_data_owner_id):
        monkeypatch.setitem(app.dependency_overrides, dep, lambda: owner_id)
    monkeypatch.setattr(routes, "check_ocr_quota", lambda _: True)
    monkeypatch.setattr(routes, "record_ocr_use", lambda _: None)
    monkeypatch.setattr(routes.s3_client, "upload_file", AsyncMock(return_value="https://example.com/photo"))
    monkeypatch.setattr(routes, "send_smtp_email", Mock(return_value=True))
    monkeypatch.setattr(routes.OCRService, "parse_receipt", AsyncMock(return_value={
        "success": True, "amount": "500000", "business_name": "Store", "date": "2025-02-01",
        "currency": "NGN", "confidence": "high", "raw_text": f"TX-1234 {EMAIL}",
    }))
    return TestClient(app)


def create(client, amount="500000", merchant="Store"):
    response = client.post("/expenses/", json={
        "amount": amount, "expense_date": "2025-02-01", "merchant": merchant,
        "category": "other", "description": "Equipment",
    })
    assert response.status_code == 201, response.text
    return response.json()


def submit(client, pk, email=EMAIL, image=IMAGE, reference="TX-1234"):
    return client.post(f"/expenses/{pk}/evidence", files={"file": ("receipt.jpg", image, "image/jpeg")},
                       data={"reference": reference, "supplier_email": email})


def link():
    return urlsplit(re.search(r"https?://\S+", routes.send_smtp_email.call_args.args[-1])[0])


def decide(client, url, decision="confirm"):
    return client.post(url.path, data={"decision": decision, "token": url.fragment})


def test_threshold_edit_splits_and_status(client, db_session):
    first = create(client, "499999.99")
    assert not first["is_draft"]
    assert not create(client, "1", "Another")["is_draft"]
    assert "same day" in create(client, "0.01", " STORE ")["verification_reason"]
    assert create(client, "50000000")["is_draft"]
    pk = first["id"]
    assert client.put(f"/expenses/{pk}", json={"amount": "500000"}).json()["is_draft"]
    inv = db_session.get(Invoice, pk)
    assert inv.paid_at is None
    with pytest.raises(ValueError, match="Manage expenses"):
        build_invoice_service(db_session).update_status(inv.issuer_id, inv.invoice_id, "paid")
    assert len(client.get("/expenses/?paid_only=true").json()) == 1


def test_only_explicit_supplier_decision_counts(client, db_session):
    draft = create(client)
    assert draft["is_draft"]
    pk = draft["id"]
    response = submit(client, pk)
    assert response.json()["verification_status"] == "evidence_submitted", response.text
    url = link()
    assert client.get(url.path).status_code == 200
    assert client.get("/expenses/?paid_only=true").json() == []
    day = date(2025, 2, 1)
    assert compute_expenses_by_date_range(db_session, draft["user_id"], day, day) == 0
    assert decide(client, url).status_code == 200
    assert compute_expenses_by_date_range(db_session, draft["user_id"], day, day) == 500000
    assert decide(client, url).status_code == 410
    paid, = client.get("/expenses/?paid_only=true").json()
    assert paid["verification_status"] == "supplier_confirmed"
    assert not paid["verified"] and not paid["is_draft"]
    assert client.put(f"/expenses/{pk}", json={"amount": "1"}).status_code == 409
    other = create(client)["id"]
    for image, ref in [(IMAGE, "DIFFERENT"), (IMAGE + b"2", "tx1234")]:
        assert "already" in submit(client, other, image=image, reference=ref).json()["verification_reason"]


@pytest.mark.parametrize("action", ["edit", "expire", "decline", "resubmit"])
def test_invalidated_request(client, db_session, action):
    pk = create(client)["id"]
    assert submit(client, pk).status_code == 200
    url = link()
    if action == "edit":
        assert client.put(f"/expenses/{pk}", json={"merchant": "Changed"}).status_code == 200
    elif action == "expire":
        db_session.get(Invoice, pk).expense_confirmation_expires = datetime.now(timezone.utc) - timedelta(days=1)
        db_session.commit()
    elif action == "decline":
        assert decide(client, url, "decline").status_code == 200
    else:
        assert submit(client, pk).status_code == 200
    assert decide(client, url).status_code == 410
    assert client.get(f"/expenses/{pk}").json()["is_draft"]


def test_invalid_uploads_and_scope(client, monkeypatch):
    pk = create(client)["id"]
    assert submit(client, pk, email="o.wner+test@gmail.com").status_code == 422
    assert submit(client, pk, image=b"invalid").status_code == 422
    assert submit(client, pk, image=IMAGE + bytes(10 * 1024 * 1024)).status_code == 413
    monkeypatch.setitem(app.dependency_overrides, get_data_owner_id, lambda: -1)
    assert submit(client, pk).status_code == 404
    routes.OCRService.parse_receipt.assert_not_called()


def test_mismatch_and_delivery_failure(client):
    pk = create(client)["id"]
    assert submit(client, pk, reference="TX-123").json()["verification_status"] == "flagged"
    routes.send_smtp_email.assert_not_called()
    routes.send_smtp_email.return_value = False
    assert "could not be sent" in submit(client, pk).json()["verification_reason"]
    assert decide(client, link()).status_code == 410
    routes.send_smtp_email.return_value = True
    assert submit(client, pk).json()["verification_status"] == "evidence_submitted"

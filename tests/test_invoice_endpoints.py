from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.api.main import app
from app.core.security import create_access_token
from app.models.models import Invoice
from app.services import invoice_pdf_share

client = TestClient(app)


def _signup_and_get_token():
    # Minimal auth flow (phone only)
    phone = "+2349990001112"
    r = client.post(
        "/auth/signup/request",
        json={
            "phone": phone,
            "email": f"{phone.lstrip('+')}@example.com",
            "name": "InvUser",
            "business_name": "Test Biz",
            "accept_terms": True,
        },
    )
    assert r.status_code == 200, r.text
    # Extract OTP from in-memory store
    from app.services.otp_service import OTPService

    svc = OTPService()
    raw = svc._store.get(f"otp:signup:{phone}")  # type: ignore[attr-defined]
    assert raw is not None
    import json

    code = json.loads(raw)["code"]
    v = client.post(
        "/auth/signup/verify",
        json={
            "phone": phone,
            "otp": code,
            "bank_name": "SuoOps Bank",
            "account_number": "0001234567",
            "account_name": "Test Biz",
        },
    )
    assert v.status_code == 200, v.text
    token = v.json()["access_token"]

    # Fund the wallet so invoice creation (3% fee) isn't blocked by the
    # ₦60 starter balance.
    from app.db.session import SessionLocal
    from app.models import models as _m

    _s = SessionLocal()
    try:
        _u = _s.query(_m.User).filter(_m.User.phone == phone).first()
        if _u is not None:
            _u.wallet_balance_kobo = 10_000_000
            _s.commit()
    finally:
        _s.close()

    # Bank details are now captured during signup verification, so no
    # follow-up PATCH is needed.
    return token


def _auth_headers(token: str):
    return {"Authorization": f"Bearer {token}"}


@patch("app.workers.tasks.generate_invoice_pdf_async.delay", MagicMock())
def test_create_and_verify_invoice_flow():
    token = _signup_and_get_token()
    headers = _auth_headers(token)

    # Create invoice
    payload = {
        "customer_name": "Alice",
        "customer_phone": "+2348001112222",
        "amount": 15000,
        "due_date": None,
    }
    ci = client.post("/invoices/", json=payload, headers=headers)
    assert ci.status_code == 200, ci.text
    inv = ci.json()
    assert "invoice_id" in inv and inv["status"] == "pending"

    # Fetch detail
    gd = client.get(f"/invoices/{inv['invoice_id']}", headers=headers)
    assert gd.status_code == 200
    detail = gd.json()
    assert detail["invoice_id"] == inv["invoice_id"]
    assert "lines" in detail

    # Public verify endpoint (no auth)
    ver = client.get(f"/invoices/{inv['invoice_id']}/verify")
    assert ver.status_code == 200, ver.text
    vj = ver.json()
    assert vj["invoice_id"] == inv["invoice_id"]
    assert vj["authentic"] is True
    assert vj["customer_name"].startswith("A")  # masked
    assert vj["verification_code"].startswith("SUP-")  # unique authenticity stamp
    assert isinstance(vj["items"], list)  # what was bought


@patch("app.workers.tasks.generate_invoice_pdf_async.delay", MagicMock())
def test_update_invoice_status():
    token = _signup_and_get_token()
    headers = _auth_headers(token)
    payload = {
        "customer_name": "Bob",
        "customer_phone": "+2348002223333",
        "amount": 5000,
    }
    ci = client.post("/invoices/", json=payload, headers=headers)
    assert ci.status_code == 200
    inv = ci.json()

    # Update status to paid
    up = client.patch(f"/invoices/{inv['invoice_id']}", json={"status": "paid"}, headers=headers)
    assert up.status_code == 200, up.text
    upd = up.json()
    assert upd["status"] == "paid"

    # List invoices should include updated status
    li = client.get("/invoices/", headers=headers)
    assert li.status_code == 200
    listed = li.json()["items"]
    assert any(i["invoice_id"] == inv["invoice_id"] and i["status"] == "paid" for i in listed)


def test_invoice_quota_endpoint():
    """Regression: /invoices/quota must not 500 (FeatureGate has no get_invoice_balance)."""
    token = _signup_and_get_token()
    headers = _auth_headers(token)

    q = client.get("/invoices/quota", headers=headers)
    assert q.status_code == 200, q.text
    body = q.json()
    assert "invoice_balance" in body
    assert isinstance(body["invoice_balance"], int)
    assert "can_create" in body


def test_contactless_invoice_pdf_share(monkeypatch, db_session, tmp_path):
    monkeypatch.chdir(tmp_path)
    tokens = {}
    store = MagicMock()
    store.set.side_effect = lambda key, value, **options: tokens.setdefault(key, value) == value
    store.get.side_effect = tokens.get
    monkeypatch.setattr(invoice_pdf_share, "get_redis_client", lambda: store)

    headers = _auth_headers(_signup_and_get_token())
    created = client.post(
        "/invoices/?async_pdf=false",
        json={"customer_name": "Walk-in customer", "amount": 15000},
        headers=headers,
    )
    assert created.status_code == 200, created.text
    invoice_id = created.json()["invoice_id"]
    assert created.json()["pdf_url"]
    assert created.json()["status"] == "awaiting_confirmation"
    assert client.get(f"/invoices/{invoice_id}", headers=headers).json()["pdf_share_available"]
    assert client.get(f"/public/invoices/{invoice_id}").json()["pdf_url"] is None

    mint = f"/invoices/{invoice_id}/pdf-share"
    assert client.post(mint).status_code == 401
    assert client.post(mint, headers=_auth_headers(create_access_token("99999"))).status_code == 404
    response = client.post(mint, headers=headers)
    assert response.status_code == 201, response.text
    token = response.json()["token"]
    store.set.assert_called_once()
    assert store.set.call_args.kwargs == {"ex": 604800, "nx": True}
    assert token not in store.set.call_args.args[0]
    path = f"/public/invoices/pdf-share/{token}"
    pdf = client.get(path)
    assert pdf.status_code == 200, pdf.text[:200]
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["cache-control"] == "private, no-store"
    assert pdf.content.startswith(b"%PDF")
    assert client.get(f"/public/invoices/pdf-share/{invoice_id}").status_code == 404

    invoice = db_session.query(Invoice).filter_by(invoice_id=invoice_id).one()
    invoice.customer.email = "present@example.com"
    db_session.commit()
    assert client.post(mint, headers=headers).status_code == 409
    assert client.get(path).status_code == 404

    invoice.customer.email = None
    invoice.status = "cancelled"
    db_session.commit()
    assert client.get(path).status_code == 404

    invoice.status = "awaiting_confirmation"
    db_session.commit()
    tokens.clear()
    assert client.get(path).status_code == 404

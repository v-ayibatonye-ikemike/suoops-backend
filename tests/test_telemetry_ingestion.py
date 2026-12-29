from fastapi.testclient import TestClient

from app.api.main import app

client = TestClient(app)


def test_telemetry_ingestion_success():
    payload = {
        "type": "oauth_start",
        "ts": "2025-11-10T12:00:00Z",
        "trace_id": "abc123",
        "detail": {"codePresent": True},
    }
    r = client.post("/telemetry/frontend", json=payload)
    assert r.status_code == 200 or r.status_code == 202
    data = r.json()
    assert data.get("status") == "accepted"

    # Scrape metrics to ensure counter incremented
    m = client.get("/metrics")
    assert m.status_code == 200
    metrics_text = m.text
    assert "suoops_telemetry_events_total" in metrics_text
    # Optionally check that an oauth_start label is present
    assert 'type="oauth_start"' in metrics_text


def test_telemetry_ingestion_missing_type():
    payload = {
        "ts": "2025-11-10T12:00:00Z",
    }
    r = client.post("/telemetry/frontend", json=payload)
    assert r.status_code == 422  # Pydantic validation returns 422
    # Validation errors may be in "detail" key
    assert "detail" in r.json()


def test_metrics_requires_token_when_configured(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "METRICS_TOKEN", "s3cret-scrape-token", raising=False)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/metrics", headers={"Authorization": "Bearer s3cret-scrape-token"})
    assert ok.status_code == 200


def test_metrics_and_sentry_debug_hidden_in_prod_without_token(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "METRICS_TOKEN", None, raising=False)
    monkeypatch.setattr(settings, "ENV", "prod", raising=False)
    assert client.get("/metrics").status_code == 404
    assert client.get("/sentry-debug").status_code == 404

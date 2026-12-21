import sys
import types

from app.core import monitoring


def test_sentry_never_starts_in_test_environment(monkeypatch):
    calls = []
    fake = types.SimpleNamespace(init=lambda **kwargs: calls.append(kwargs))
    monkeypatch.setitem(sys.modules, "sentry_sdk", fake)
    monkeypatch.setattr(monitoring, "_initialized", False)
    monkeypatch.setattr(monitoring.settings, "SENTRY_DSN", "https://key@o1.ingest.sentry.io/1", raising=False)
    monkeypatch.setattr(monitoring.settings, "ENV", "test", raising=False)
    monitoring.init_monitoring()
    assert calls == []

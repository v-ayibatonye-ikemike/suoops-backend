"""X-Forwarded-For must be read from the RIGHT (trusted proxy hops) so a client
can't spoof their IP by prepending fake entries."""

from __future__ import annotations

from starlette.requests import Request

from app.core.admin_security import get_client_ip
from app.core.config import settings


def _req(xff: str | None = None, real_ip: str | None = None, peer: str = "127.0.0.1") -> Request:
    headers: list[tuple[bytes, bytes]] = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    if real_ip is not None:
        headers.append((b"x-real-ip", real_ip.encode()))
    return Request({"type": "http", "headers": headers, "client": (peer, 5555)})


def test_single_trusted_hop_ignores_spoofed_left_entry(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    # Client prepends a fake IP; the trusted proxy appends the real peer on the
    # right. We must return the real one, not the spoofed leftmost.
    assert get_client_ip(_req(xff="203.0.113.9, 41.58.1.2")) == "41.58.1.2"


def test_single_entry_is_the_client(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    assert get_client_ip(_req(xff="41.58.1.2")) == "41.58.1.2"


def test_two_trusted_hops(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 2, raising=False)
    # client, then the first proxy's IP appended by the second proxy.
    assert get_client_ip(_req(xff="41.58.1.2, 10.0.0.1")) == "41.58.1.2"


def test_falls_back_to_peer_without_xff(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    assert get_client_ip(_req(peer="8.8.8.8")) == "8.8.8.8"


def test_rate_limit_key_prefers_cf_connecting_ip(monkeypatch):
    from app.api.rate_limit import get_rate_limit_ip, get_user_identifier

    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    req = Request(
        {
            "type": "http",
            "headers": [(b"cf-connecting-ip", b"41.58.1.2"), (b"x-forwarded-for", b"41.58.1.2, 172.70.0.1")],
            "client": ("10.0.0.5", 5555),
        }
    )
    assert get_rate_limit_ip(req) == "41.58.1.2"
    assert get_user_identifier(req).startswith("41.58.1.2:")


def test_rate_limit_key_uses_xff_then_peer(monkeypatch):
    from app.api.rate_limit import get_rate_limit_ip

    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    assert get_rate_limit_ip(_req(xff="203.0.113.9, 41.58.1.2", peer="10.0.0.5")) == "41.58.1.2"
    assert get_rate_limit_ip(_req(peer="8.8.8.8")) == "8.8.8.8"


def _cf_req(cf_ip: str, xff: str | None, peer: str) -> Request:
    headers = [(b"cf-connecting-ip", cf_ip.encode())]
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode()))
    return Request({"type": "http", "headers": headers, "client": (peer, 5555)})


def test_spoofed_cf_header_from_non_cloudflare_peer_is_ignored(monkeypatch):
    from app.api.rate_limit import get_rate_limit_ip

    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    # Attacker hits the origin directly: Caddy appends the attacker's own IP.
    req = _cf_req("1.2.3.4", "41.58.1.2", peer="10.0.0.5")
    assert get_client_ip(req) == "41.58.1.2"
    assert get_rate_limit_ip(req) == "41.58.1.2"
    # No proxy at all, direct socket from a non-Cloudflare address.
    assert get_client_ip(_cf_req("1.2.3.4", None, peer="8.8.8.8")) == "8.8.8.8"


def test_cloudflare_peer_uses_cf_connecting_ip(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXY_HOPS", 1, raising=False)
    # Cloudflare edge (IPv4 and IPv6) appended by Caddy as the rightmost entry.
    assert get_client_ip(_cf_req("41.58.1.2", "203.0.113.9, 162.158.1.1", peer="10.0.0.5")) == "41.58.1.2"
    assert get_client_ip(_cf_req("2001:db8::1", "2606:4700::1", peer="10.0.0.5")) == "2001:db8::1"
    # Direct Cloudflare socket peer, no XFF.
    assert get_client_ip(_cf_req("41.58.1.2", None, peer="104.16.0.1")) == "41.58.1.2"
    # A garbage CF header falls back to hop counting.
    assert get_client_ip(_cf_req("not-an-ip", "162.158.1.1", peer="10.0.0.5")) == "162.158.1.1"

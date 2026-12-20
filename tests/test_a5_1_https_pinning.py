import socket
import ssl

import pytest

from core.egress import EgressBlockedError, EgressGate, SsrfBlockedError
from core.web_reader import fetch_page


def test_a5_7_ssrf_blocked_error_is_subclass_and_message_is_clear():
    gate = EgressGate(mode="auto", trusted_hosts=[])
    with pytest.raises(SsrfBlockedError):
        gate.safe_get("http://127.0.0.1:8080/admin", purpose="fetch_page", timeout=2.0)

    # Through fetch_page tool: must NOT say "offline mode"
    out = fetch_page("http://169.254.169.254/latest/meta-data/", egress=gate)
    assert "network safety policy" in out.lower()
    assert "offline mode" not in out.lower()

    # Offline mode still says "offline mode"
    off_gate = EgressGate(mode="offline", trusted_hosts=[])
    out_off = fetch_page("https://example.com/page", egress=off_gate)
    assert "offline mode" in out_off.lower()


def test_a5_1_https_connects_only_to_validated_ip_defeating_dns_rebinding(monkeypatch):
    gate = EgressGate(mode="auto", trusted_hosts=[])
    lookups = {"n": 0}

    def rebinding_getaddrinfo(host, port, *a, **kw):
        if host == "rebind.test":
            lookups["n"] += 1
            # First lookup returns public IP, any second lookup returns 127.0.0.1!
            ip = "93.184.216.34" if lookups["n"] == 1 else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]
        raise socket.gaierror("unexpected host")

    monkeypatch.setattr(socket, "getaddrinfo", rebinding_getaddrinfo)

    connected_dests = []

    def fake_create_connection(address, *a, **kw):
        connected_dests.append(address)
        raise ConnectionRefusedError("stop before real network")

    import urllib3.util.connection as u3_conn

    monkeypatch.setattr(u3_conn, "create_connection", fake_create_connection)
    monkeypatch.setattr(socket, "create_connection", fake_create_connection)

    with pytest.raises(Exception):
        gate.safe_get("https://rebind.test/secret", purpose="fetch_page", timeout=2.0)

    assert len(connected_dests) >= 1
    for dest_host, dest_port in connected_dests:
        assert dest_host == "93.184.216.34", f"HTTPS connected to {dest_host!r} instead of pinned IP!"
        assert dest_port == 443

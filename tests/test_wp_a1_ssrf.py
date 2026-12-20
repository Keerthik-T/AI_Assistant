from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading

import pytest

from core.egress import EgressBlockedError, EgressGate


@pytest.mark.parametrize("mode", ["auto", "offline"])
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/admin",
        "http://[::1]:8080/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.1/router",
    ],
)
def test_wp_a1_blocks_internal_ips(mode, url):
    gate = EgressGate(mode=mode, trusted_hosts=[])
    with pytest.raises(EgressBlockedError):
        gate.safe_get(url, purpose="fetch_page", timeout=2.0)


@pytest.mark.parametrize("mode", ["auto", "offline"])
def test_wp_a1_blocks_hostname_resolving_to_private_ip(mode, monkeypatch):
    gate = EgressGate(mode=mode, trusted_hosts=[])
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", port or 80))
        ],
    )
    with pytest.raises(EgressBlockedError):
        gate.safe_get("http://rebind.example.com/secret", purpose="fetch_page", timeout=2.0)


@pytest.mark.parametrize("mode", ["auto", "offline"])
@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://127.0.0.1:8080/admin",
        "http://[::1]:8080/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.1/router",
    ],
)
def test_wp_a1_blocks_redirect_to_internal_ips(mode, redirect_target, monkeypatch):
    # Fake public IP DNS for public.example.com -> 93.184.216.34, redirect to internal target
    gate = EgressGate(mode=mode, trusted_hosts=[])

    def fake_getaddrinfo(host, port, *a, **kw):
        if host == "public.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 80))]
        raise socket.gaierror("blocked")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    class FakeResp:
        status_code = 302
        headers = {"Location": redirect_target}

        def close(self):
            pass

    monkeypatch.setattr("core.egress.requests.request", lambda *a, **kw: FakeResp())
    with pytest.raises(EgressBlockedError):
        gate.safe_get("http://public.example.com/start", purpose="fetch_page", timeout=2.0)


def test_wp_a1_trusted_host_is_allowed():
    class H(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            body = b"trusted ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_address[1]
        gate = EgressGate(mode="auto", trusted_hosts=["127.0.0.1"])
        resp = gate.safe_get(f"http://127.0.0.1:{port}/ok", purpose="fetch_page", timeout=3.0)
        try:
            assert resp.status_code == 200
            assert resp.text == "trusted ok"
        finally:
            resp.close()
    finally:
        srv.shutdown()
        srv.server_close()

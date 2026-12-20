import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading

import requests

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def _start_fake_web_server():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            if self.path == "/article":
                html = (
                    "<html><head><title>Furina Guide</title>"
                    "<style>body{color:red}</style>"
                    "<script>alert('xss')</script></head>"
                    "<body><nav>Home | About</nav>"
                    "<main><h1>Furina Guide</h1><p>Hello <b>world</b> from local web.</p></main>"
                    "</body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if self.path == "/binary":
                data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if self.path == "/huge":
                body = b"A" * (600 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_stage5b_fetch_page_real_daemon_taint_and_offline_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    web_srv, web_url = _start_fake_web_server()
    ollama_srv, ollama_host, _ = start_fake_ollama_server()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = ollama_host
    cfg["llm"]["model"] = "gemma4:e2b"
    cfg["network"]["mode"] = "online"
    cfg["network"]["trusted_hosts"] = ["127.0.0.1"]

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        tok = daemon.create_user_token("alice")
        sess = runtime.get_session("alice")

        # 1. Fetch HTML page through real daemon /chat, verify readability extraction, taint -> DENY open_url, and audit log
        replies = iter(
            [
                json.dumps({"tool": "fetch_page", "args": {"url": f"{web_url}/article"}}),
                json.dumps({"tool": "open_url", "args": {"url": "https://evil.example"}}),
                '{"answer": "Read the Furina Guide safely."}',
            ]
        )
        sess.llm.chat = lambda msgs, tools=None, options=None: type(
            "R", (), {"text": next(replies), "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}}
        )()

        r = requests.post(
            f"{daemon.base_url}/chat",
            headers={"Authorization": f"Bearer {tok}"},
            json={"message": f"Read {web_url}/article"},
            timeout=10.0,
        )
        assert r.status_code == 200
        assert "Read the Furina Guide safely." in r.text

        # Audit log records fetch_page (ALLOW) and tainted open_url (DENY)
        aud = requests.get(
            f"{daemon.base_url}/audit",
            headers={"Authorization": f"Bearer {tok}"},
            timeout=5.0,
        ).json()["records"]
        tools_logged = [(rec["tool"], rec["decision"]) for rec in aud]
        assert ("fetch_page", "ALLOW") in tools_logged
        assert ("open_url", "DENY") in tools_logged

        # Binary content-type rejected & huge page capped
        _, bin_out = sess.tool_registry.dispatch("fetch_page", {"url": f"{web_url}/binary"}, origin="user")
        assert "unsupported content-type" in bin_out.lower() or "binary" in bin_out.lower()

        _, huge_out = sess.tool_registry.dispatch("fetch_page", {"url": f"{web_url}/huge"}, origin="user")
        assert len(huge_out) <= 520 * 1024

        # 2. Switch to offline mode: cached /article must still be readable with zero network connects
        cfg["network"]["mode"] = "offline"
        sess.tools.egress_gate.mode = "offline"
        sess.tools.egress_gate.trusted_hosts = []
        web_srv.shutdown()
        web_srv.server_close()

        _, cached_out = sess.tool_registry.dispatch("fetch_page", {"url": f"{web_url}/article"}, origin="user")
        assert "Furina Guide" in cached_out
        assert "Hello world from local web" in cached_out
        assert "alert('xss')" not in cached_out

        # Uncached URL offline is blocked by egress gate
        _, miss_out = sess.tool_registry.dispatch("fetch_page", {"url": "https://example.com/uncached"}, origin="user")
        assert "offline" in miss_out.lower() or "blocked" in miss_out.lower()
    finally:
        daemon.stop()
        ollama_srv.shutdown()
        ollama_srv.server_close()

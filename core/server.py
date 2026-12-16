"""Localhost-only HTTP/NDJSON daemon API for FurinaOS CoreRuntime."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import queue
import secrets
import threading
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import psutil

from core.runtime import CoreRuntime
from paths import data_dir

logger = logging.getLogger("furinaos")


class DaemonAlreadyRunningError(RuntimeError):
    """Raised when a FurinaOS daemon lock is already held by a live process."""


def ensure_daemon_token(root: Optional[Path] = None) -> str:
    """Load or generate the per-install bearer token in <data_dir>/daemon.token."""
    base = Path(root).resolve() if root is not None else data_dir()
    base.mkdir(parents=True, exist_ok=True)
    tok_path = base / "daemon.token"
    if tok_path.exists():
        existing = tok_path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    tmp_path = tok_path.with_suffix(".tmp")
    tmp_path.write_text(token, encoding="utf-8")
    os.replace(tmp_path, tok_path)
    try:
        os.chmod(tok_path, 0o600)
    except OSError:
        pass
    return token


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        return psutil.pid_exists(pid)
    except Exception:
        return False


class DaemonLock:
    """Single-daemon lock file at <data_dir>/daemon.lock."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.base = Path(root).resolve() if root is not None else data_dir()
        self.lock_path = self.base / "daemon.lock"
        self.info_path = self.base / "daemon.json"
        self._acquired = False

    def acquire(self, host: str, port: int) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        if self.lock_path.exists():
            try:
                info = json.loads(self.lock_path.read_text(encoding="utf-8"))
                pid = int(info.get("pid", 0))
            except Exception:
                pid = 0
            if pid and _is_pid_alive(pid):
                raise DaemonAlreadyRunningError(
                    f"FurinaOS daemon is already running (pid={pid}) for {self.base}."
                )
        payload = json.dumps({"pid": os.getpid(), "host": host, "port": port})
        tmp = self.lock_path.with_suffix(".tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.lock_path)
        self.info_path.write_text(payload, encoding="utf-8")
        self._acquired = True

    def release(self) -> None:
        if not self._acquired:
            return
        for p in (self.lock_path, self.info_path):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass
        self._acquired = False


class DaemonServer:
    """Localhost-only ThreadingHTTPServer wrapping CoreRuntime."""

    def __init__(
        self,
        runtime: Optional[CoreRuntime] = None,
        host: str = "127.0.0.1",
        port: int = 0,
        data_root: Optional[Path] = None,
    ) -> None:
        self.data_root = Path(data_root).resolve() if data_root is not None else data_dir()
        self.runtime = runtime or CoreRuntime(data_root=self.data_root)
        self.host = host
        self.port = int(port)
        self.token = ensure_daemon_token(self.data_root)
        self._lock = DaemonLock(self.data_root)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "DaemonServer":
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0:
                    return {}
                raw = self.rfile.read(length).decode("utf-8")
                data = json.loads(raw) if raw else {}
                return data if isinstance(data, dict) else {}

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if auth == f"Bearer {server_ref.token}":
                    return True
                self._send_json(401, {"error": "unauthorized"})
                return False

            def _user_id(self, query: dict[str, list[str]], body: Optional[dict] = None) -> str:
                if body and body.get("user_id"):
                    return str(body["user_id"])
                if "user_id" in query and query["user_id"]:
                    return str(query["user_id"][0])
                hdr = self.headers.get("X-Furina-User", "").strip()
                return hdr or "default"

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)

                if path == "/health":
                    self._send_json(200, {"ok": True, "pid": os.getpid()})
                    return

                if not self._check_auth():
                    return

                uid = self._user_id(query)
                try:
                    if path == "/models":
                        self._send_json(200, server_ref.runtime.list_models(user_id=uid))
                    elif path == "/personas":
                        self._send_json(200, server_ref.runtime.list_personas(user_id=uid))
                    elif path == "/memories":
                        self._send_json(
                            200, {"memories": server_ref.runtime.list_memories(user_id=uid)}
                        )
                    elif path == "/history":
                        self._send_json(
                            200, {"turns": server_ref.runtime.get_history(user_id=uid)}
                        )
                    elif path == "/jobs":
                        self._send_json(200, server_ref.runtime.list_jobs(user_id=uid))
                    else:
                        self._send_json(404, {"error": "not found"})
                except Exception as e:
                    self._send_json(400, {"error": str(e)})

            def do_POST(self):
                if not self._check_auth():
                    return
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                body = self._read_json()
                uid = self._user_id(query, body)

                try:
                    if path == "/chat":
                        prompt = str(body.get("prompt", ""))
                        origin = str(body.get("origin", "user"))
                        q: queue.Queue[Optional[tuple[str, dict[str, Any]]]] = queue.Queue()

                        def on_event(ev_type: str, data: dict[str, Any]) -> None:
                            q.put((ev_type, data))

                        server_ref.runtime.add_listener(on_event)

                        def run_worker():
                            try:
                                res = server_ref.runtime.run_turn(
                                    prompt,
                                    user_id=uid,
                                    origin=origin,
                                )
                                q.put(("done", res))
                            except Exception as exc:
                                q.put(("error", {"error": str(exc)}))
                            finally:
                                server_ref.runtime.remove_listener(on_event)
                                q.put(None)

                        threading.Thread(target=run_worker, daemon=True).start()

                        self.send_response(200)
                        self.send_header("Content-Type", "application/x-ndjson")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()

                        while True:
                            item = q.get()
                            if item is None:
                                break
                            ev_type, data = item
                            line = json.dumps({"event": ev_type, "data": data}) + "\n"
                            self.wfile.write(line.encode("utf-8"))
                            self.wfile.flush()
                        return

                    if path.startswith("/confirmations/"):
                        req_id = path.split("/confirmations/", 1)[1].strip()
                        allowed = bool(body.get("allowed", False))
                        ok = server_ref.runtime.answer_confirmation(req_id, allowed)
                        self._send_json(200, {"ok": ok, "request_id": req_id})
                        return

                    if path == "/models":
                        model = server_ref.runtime.set_model(
                            str(body.get("model", "")), user_id=uid
                        )
                        self._send_json(200, {"model": model})
                        return

                    if path == "/personas":
                        pack = server_ref.runtime.set_persona(
                            str(body.get("persona_id", "")), user_id=uid
                        )
                        self._send_json(
                            200, {"persona": pack.id, "display_name": pack.display_name}
                        )
                        return

                    if path == "/memories":
                        out = server_ref.runtime.remember(
                            str(body.get("fact", "")),
                            category=str(body.get("category", "general")),
                            source="user_stated",
                            user_id=uid,
                        )
                        self._send_json(200, {"result": out})
                        return

                    if path == "/history/export":
                        raw_path = body.get("path")
                        saved = server_ref.runtime.export_history(
                            out_path=Path(raw_path) if raw_path else None, user_id=uid
                        )
                        self._send_json(200, {"path": str(saved)})
                        return

                    self._send_json(404, {"error": "not found"})
                except Exception as e:
                    self._send_json(400, {"error": str(e)})

            def do_DELETE(self):
                if not self._check_auth():
                    return
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                uid = self._user_id(query)
                if path.startswith("/memories/"):
                    doc_id = path.split("/memories/", 1)[1].strip()
                    ok = server_ref.runtime.delete_memory(doc_id, user_id=uid)
                    self._send_json(200, {"deleted": ok, "id": doc_id})
                    return
                self._send_json(404, {"error": "not found"})

        self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self._httpd.server_port
        try:
            self._lock.acquire(self.host, self.port)
        except Exception:
            self._httpd.server_close()
            self._httpd = None
            raise

        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="furinaos-daemon", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self._lock.release()
        self.runtime.shutdown()

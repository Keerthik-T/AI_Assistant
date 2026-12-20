"""Localhost-only HTTP/NDJSON daemon API for FurinaOS CoreRuntime."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import secrets
import sys
import threading
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import psutil

from core.runtime import CoreRuntime
from core.user_context import normalize_user_id
from paths import data_dir

logger = logging.getLogger("furinaos")

MAX_BODY_BYTES = 1024 * 1024  # 1 MB


class DaemonAlreadyRunningError(RuntimeError):
    """Raised when a FurinaOS daemon lock is already held by a live process."""


def _restrict_file_permissions(path: Path) -> None:
    if sys.platform == "win32":
        logger.warning(
            "File permissions (0600) are not enforced on Windows for %s; prefer keyring storage.",
            path,
        )
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        logger.warning("Failed to set 0600 permissions on %s", path)


def _keyring_get(service_key: str) -> Optional[str]:
    try:
        import keyring  # type: ignore

        val = keyring.get_password("furinaos", service_key)
        return str(val).strip() if val else None
    except Exception:
        return None


def _keyring_set(service_key: str, secret_val: str) -> bool:
    try:
        import keyring  # type: ignore

        keyring.set_password("furinaos", service_key, secret_val)
        return True
    except Exception:
        return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class TokenStore:
    """Stores hashed per-user and optional admin bearer tokens in <data_dir>/tokens.json."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.base = Path(root).resolve() if root is not None else data_dir()
        self.tokens_path = self.base / "tokens.json"
        self._lock = threading.Lock()

    def _load_locked(self) -> list[dict[str, str]]:
        if not self.tokens_path.exists():
            return []
        try:
            data = json.loads(self.tokens_path.read_text(encoding="utf-8"))
            tokens = data.get("tokens", []) if isinstance(data, dict) else []
            return [t for t in tokens if isinstance(t, dict) and t.get("token_hash")]
        except Exception:
            logger.exception("Failed to read %s", self.tokens_path)
            return []

    def _save_locked(self, tokens: list[dict[str, str]]) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        tmp = self.tokens_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"tokens": tokens}, indent=2), encoding="utf-8")
        os.replace(tmp, self.tokens_path)
        _restrict_file_permissions(self.tokens_path)

    def add_token(self, user_id: str, role: str = "user") -> str:
        uid = normalize_user_id(user_id)
        if role not in ("user", "admin"):
            raise ValueError(f"Invalid token role: {role}")
        token = secrets.token_urlsafe(32)
        self.register_existing_token(uid, token, role=role)
        return token

    def register_existing_token(self, user_id: str, token: str, role: str = "user") -> None:
        uid = normalize_user_id(user_id)
        tok_hash = _hash_token(token)
        with self._lock:
            tokens = self._load_locked()
            tokens = [
                t
                for t in tokens
                if not secrets.compare_digest(str(t.get("token_hash", "")), tok_hash)
            ]
            tokens.append({"user_id": uid, "token_hash": tok_hash, "role": role})
            self._save_locked(tokens)

    def verify(self, token: str) -> Optional[tuple[str, str]]:
        if not token:
            return None
        candidate_hash = _hash_token(token)
        with self._lock:
            tokens = self._load_locked()
        matched: Optional[tuple[str, str]] = None
        for rec in tokens:
            stored = str(rec.get("token_hash", ""))
            if stored and secrets.compare_digest(candidate_hash, stored):
                matched = (str(rec.get("user_id", "default")), str(rec.get("role", "user")))
        return matched


def ensure_daemon_token(root: Optional[Path] = None, user_id: str = "default") -> str:
    """Load or generate a per-user bearer token and ensure its hash is in tokens.json."""
    base = Path(root).resolve() if root is not None else data_dir()
    base.mkdir(parents=True, exist_ok=True)
    uid = normalize_user_id(user_id)
    store = TokenStore(base)
    kr_key = f"token:{base}:{uid}"

    existing = _keyring_get(kr_key)
    tok_path = base / ("daemon.token" if uid == "default" else f"user_{uid}.token")
    if not existing and tok_path.exists():
        raw = tok_path.read_text(encoding="utf-8").strip()
        if raw:
            existing = raw

    if existing:
        if store.verify(existing) is None:
            store.register_existing_token(uid, existing, role="user")
        return existing

    token = store.add_token(uid, role="user")
    if not _keyring_set(kr_key, token):
        tmp_path = tok_path.with_suffix(".tmp")
        tmp_path.write_text(token, encoding="utf-8")
        os.replace(tmp_path, tok_path)
        _restrict_file_permissions(tok_path)
    return token


def _is_pid_alive(pid: int, expected_create_time: Optional[float] = None) -> bool:
    if pid <= 0:
        return False
    try:
        if not psutil.pid_exists(pid):
            return False
        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        if expected_create_time is not None:
            if abs(float(proc.create_time()) - float(expected_create_time)) > 1.0:
                return False
        return True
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
        create_time = psutil.Process(os.getpid()).create_time()
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "create_time": create_time,
                "host": host,
                "port": port,
            }
        )
        for _ in range(3):
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                _restrict_file_permissions(self.lock_path)
                tmp_info = self.info_path.with_suffix(".tmp")
                tmp_info.write_text(payload, encoding="utf-8")
                os.replace(tmp_info, self.info_path)
                self._acquired = True
                return
            except FileExistsError:
                try:
                    info = json.loads(self.lock_path.read_text(encoding="utf-8"))
                    pid = int(info.get("pid", 0))
                    exp_ct = info.get("create_time")
                except Exception:
                    pid = 0
                    exp_ct = None
                if pid and _is_pid_alive(pid, expected_create_time=exp_ct):
                    raise DaemonAlreadyRunningError(
                        f"FurinaOS daemon is already running (pid={pid}) for {self.base}."
                    )
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass
        raise DaemonAlreadyRunningError(
            f"Unable to acquire FurinaOS daemon lock for {self.base}."
        )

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
        self.token_store = TokenStore(self.data_root)
        self.token = ensure_daemon_token(self.data_root, user_id="default")
        self._lock = DaemonLock(self.data_root)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def create_user_token(self, user_id: str, role: str = "user") -> str:
        return self.token_store.add_token(user_id, role=role)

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

            def _read_json(self) -> Optional[dict[str, Any]]:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    length = int(raw_len)
                except ValueError:
                    self._send_json(400, {"error": "invalid content-length"})
                    return None
                if length < 0:
                    self._send_json(400, {"error": "invalid content-length"})
                    return None
                if length > MAX_BODY_BYTES:
                    self._send_json(413, {"error": "request body too large"})
                    return None
                if length == 0:
                    return {}
                try:
                    raw = self.rfile.read(length).decode("utf-8")
                    data = json.loads(raw) if raw else {}
                except Exception:
                    self._send_json(400, {"error": "invalid json"})
                    return None
                return data if isinstance(data, dict) else {}

            def _authenticate(self) -> Optional[tuple[str, str]]:
                auth = self.headers.get("Authorization", "")
                if auth.startswith("Bearer "):
                    token = auth[len("Bearer ") :].strip()
                    verified = server_ref.token_store.verify(token)
                    if verified is not None:
                        return verified
                self._send_json(401, {"error": "unauthorized"})
                return None

            def _user_id(
                self,
                auth_user: str,
                auth_role: str,
                query: dict[str, list[str]],
                body: Optional[dict] = None,
            ) -> str:
                if auth_role == "admin":
                    if body and body.get("user_id"):
                        return normalize_user_id(str(body["user_id"]))
                    if "user_id" in query and query["user_id"]:
                        return normalize_user_id(str(query["user_id"][0]))
                    hdr = self.headers.get("X-Furina-User", "").strip()
                    if hdr:
                        return normalize_user_id(hdr)
                return auth_user

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)

                if path == "/health":
                    self._send_json(200, {"ok": True, "pid": os.getpid()})
                    return

                auth = self._authenticate()
                if auth is None:
                    return
                auth_user, auth_role = auth
                uid = self._user_id(auth_user, auth_role, query)
                try:
                    if path == "/events":
                        q: queue.Queue[Optional[tuple[str, dict[str, Any]]]] = queue.Queue()

                        def on_global_event(ev_type: str, data: dict[str, Any]) -> None:
                            if ev_type not in ("reminder_due", "job_update", "system_warning"):
                                return
                            if ev_type != "system_warning" and (data or {}).get("user_id") != uid:
                                return
                            q.put((ev_type, data))

                        server_ref.runtime.add_listener(on_global_event)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/x-ndjson")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.flush()
                        try:
                            while not server_ref.runtime.supervisor.stop_event.is_set():
                                try:
                                    item = q.get(timeout=0.5)
                                except queue.Empty:
                                    continue
                                if item is None:
                                    break
                                ev_type, data = item
                                line = json.dumps({"event": ev_type, "data": data}) + "\n"
                                self.wfile.write(line.encode("utf-8"))
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            pass
                        finally:
                            server_ref.runtime.remove_listener(on_global_event)
                        return

                    if path == "/status":
                        self._send_json(200, server_ref.runtime.get_status())
                    elif path == "/profile":
                        from core.user_profile import UserProfileStore

                        sess = server_ref.runtime.get_session(uid)
                        self._send_json(200, UserProfileStore(sess.ctx.root).get_profile())
                    elif path == "/audit":
                        limit = int(query.get("limit", ["50"])[0])
                        self._send_json(
                            200,
                            {
                                "user_id": uid,
                                "records": server_ref.runtime.tail_audit(user_id=uid, limit=limit),
                            },
                        )
                    elif path == "/models":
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
                    elif path.startswith("/jobs/"):
                        job_id = path.split("/jobs/", 1)[1].strip()
                        job = server_ref.runtime.get_job(job_id, user_id=uid)
                        if job is None:
                            self._send_json(404, {"error": "not found"})
                        else:
                            self._send_json(200, job)
                    else:
                        self._send_json(404, {"error": "not found"})
                except ValueError:
                    logger.exception("Bad GET request for %s", path)
                    self._send_json(400, {"error": "bad request"})
                except Exception:
                    logger.exception("Internal error on GET %s", path)
                    self._send_json(500, {"error": "internal error"})

            def do_POST(self):
                auth = self._authenticate()
                if auth is None:
                    return
                auth_user, auth_role = auth
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                body = self._read_json()
                if body is None:
                    return
                uid = self._user_id(auth_user, auth_role, query, body)

                try:
                    if path == "/chat":
                        prompt = str(body.get("prompt", ""))
                        origin = "user"
                        q: queue.Queue[Optional[tuple[str, dict[str, Any]]]] = queue.Queue()

                        def on_event(ev_type: str, data: dict[str, Any]) -> None:
                            q.put((ev_type, data))

                        def run_worker():
                            try:
                                res = server_ref.runtime.run_turn(
                                    prompt,
                                    user_id=uid,
                                    origin=origin,
                                    event_callback=on_event,
                                )
                                q.put(("done", res))
                            except Exception:
                                logger.exception("Chat worker failed for user=%s", uid)
                                q.put(("error", {"error": "internal error"}))
                            finally:
                                q.put(None)

                        threading.Thread(target=run_worker, daemon=True).start()

                        self.send_response(200)
                        self.send_header("Content-Type", "application/x-ndjson")
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.flush()

                        try:
                            while True:
                                item = q.get()
                                if item is None:
                                    break
                                ev_type, data = item
                                line = json.dumps({"event": ev_type, "data": data}) + "\n"
                                self.wfile.write(line.encode("utf-8"))
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            pass
                        return

                    if path.startswith("/confirmations/"):
                        req_id = path.split("/confirmations/", 1)[1].strip()
                        allowed = bool(body.get("allowed", False))
                        try:
                            ok = server_ref.runtime.answer_confirmation(
                                req_id,
                                allowed,
                                user_id=uid,
                                is_admin=(auth_role == "admin"),
                            )
                        except PermissionError:
                            self._send_json(403, {"error": "forbidden"})
                            return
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

                    if path == "/jobs":
                        try:
                            job = server_ref.runtime.create_job(
                                kind=str(body.get("kind", "noop")),
                                params=body.get("params") or {},
                                grants=list(body.get("grants") or []),
                                user_id=uid,
                                schedule_cron=str(body.get("schedule_cron", "")),
                                idempotent=body.get("idempotent"),
                                next_run_at=float(body.get("next_run_at", 0.0) or 0.0),
                                interval_seconds=float(body.get("interval_seconds", 0.0) or 0.0),
                                from_model=bool(body.get("from_model", False)),
                            )
                        except PermissionError as e:
                            self._send_json(403, {"error": str(e)})
                            return
                        self._send_json(200, job)
                        return

                    if path.startswith("/jobs/") and path.endswith("/cancel"):
                        job_id = path[len("/jobs/") : -len("/cancel")].strip("/")
                        job = server_ref.runtime.cancel_job(job_id, user_id=uid)
                        if job is None:
                            self._send_json(404, {"error": "not found"})
                        else:
                            self._send_json(200, job)
                        return

                    if path.startswith("/jobs/") and path.endswith("/approve"):
                        job_id = path[len("/jobs/") : -len("/approve")].strip("/")
                        try:
                            job = server_ref.runtime.approve_job(
                                job_id, user_id=uid, is_admin=(auth_role == "admin")
                            )
                        except PermissionError:
                            self._send_json(403, {"error": "forbidden"})
                            return
                        if job is None:
                            self._send_json(404, {"error": "not found"})
                        else:
                            self._send_json(200, job)
                        return

                    if path.startswith("/jobs/") and path.endswith("/reject"):
                        job_id = path[len("/jobs/") : -len("/reject")].strip("/")
                        try:
                            job = server_ref.runtime.reject_job(
                                job_id, user_id=uid, is_admin=(auth_role == "admin")
                            )
                        except PermissionError:
                            self._send_json(403, {"error": "forbidden"})
                            return
                        if job is None:
                            self._send_json(404, {"error": "not found"})
                        else:
                            self._send_json(200, job)
                        return

                    if path == "/profile/review":
                        from core.user_profile import UserProfileStore

                        sess = server_ref.runtime.get_session(uid)
                        res = UserProfileStore(sess.ctx.root).review_item(
                            str(body.get("item_id", "")),
                            str(body.get("action", "")),
                        )
                        if res is None:
                            self._send_json(404, {"error": "not found"})
                        else:
                            self._send_json(200, res)
                        return

                    if path == "/profile/forget":
                        from core.user_profile import UserProfileStore

                        sess = server_ref.runtime.get_session(uid)
                        removed = UserProfileStore(sess.ctx.root).forget_item(str(body.get("query", "")))
                        self._send_json(200, {"removed": removed})
                        return

                    if path == "/history/export":
                        saved = server_ref.runtime.export_history(
                            out_path=None, user_id=uid
                        )
                        self._send_json(200, {"path": str(saved)})
                        return

                    self._send_json(404, {"error": "not found"})
                except ValueError:
                    logger.exception("Bad POST request for %s", path)
                    self._send_json(400, {"error": "bad request"})
                except Exception:
                    logger.exception("Internal error on POST %s", path)
                    self._send_json(500, {"error": "internal error"})

            def do_DELETE(self):
                auth = self._authenticate()
                if auth is None:
                    return
                auth_user, auth_role = auth
                parsed = urlparse(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                uid = self._user_id(auth_user, auth_role, query)
                try:
                    if path.startswith("/memories/"):
                        doc_id = path.split("/memories/", 1)[1].strip()
                        ok = server_ref.runtime.delete_memory(doc_id, user_id=uid)
                        self._send_json(200, {"deleted": ok, "id": doc_id})
                        return
                    self._send_json(404, {"error": "not found"})
                except ValueError:
                    logger.exception("Bad DELETE request for %s", path)
                    self._send_json(400, {"error": "bad request"})
                except Exception:
                    logger.exception("Internal error on DELETE %s", path)
                    self._send_json(500, {"error": "internal error"})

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
        self.runtime.start_background_services()
        return self

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        self._lock.release()
        self.runtime.shutdown()

"""Thin HTTP/NDJSON API client for the FurinaOS local daemon."""

import json
import os
from pathlib import Path
import threading
from typing import Any, Callable, Optional

from core.egress import build_egress_session
from core.server import DaemonAlreadyRunningError, DaemonServer, ensure_daemon_token
from paths import data_dir


class DaemonAPIClient:
    """Client for the localhost FurinaOS daemon API."""

    def __init__(
        self,
        base_url: str,
        token: str,
        user_id: str = "default",
        timeout: float = 120.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.user_id = user_id
        self.timeout = timeout
        self._session = build_egress_session(purpose="daemon_client")

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "X-Furina-User": self.user_id,
            "Content-Type": "application/json",
        }

    def health(self) -> dict[str, Any]:
        resp = self._session.get(f"{self.base_url}/health", timeout=2.0)
        resp.raise_for_status()
        return resp.json()

    def answer_confirmation(self, request_id: str, allowed: bool) -> bool:
        resp = self._session.post(
            f"{self.base_url}/confirmations/{request_id}",
            headers=self._headers(),
            json={"allowed": bool(allowed)},
            timeout=5.0,
        )
        resp.raise_for_status()
        return bool(resp.json().get("ok"))

    def chat(
        self,
        prompt: str,
        on_event: Optional[Callable[[str, dict[str, Any]], None]] = None,
        on_confirm: Optional[Callable[[str, str], bool]] = None,
        origin: str = "user",
    ) -> dict[str, Any]:
        final_result: dict[str, Any] = {"route": "chat", "text": "", "logs": []}
        with self._session.post(
            f"{self.base_url}/chat",
            headers=self._headers(),
            json={"prompt": prompt, "user_id": self.user_id, "origin": origin},
            stream=True,
            timeout=self.timeout,
        ) as resp:
            resp.raise_for_status()
            for raw_line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                if not raw_line:
                    continue
                msg = json.loads(raw_line)
                ev = msg.get("event", "")
                data = msg.get("data") or {}
                if on_event is not None:
                    on_event(ev, data)
                if ev == "confirmation_request":
                    req_id = data.get("request_id", "")
                    title = data.get("title", "Confirm")
                    message = data.get("message", "")

                    def _handle_confirm(rid=req_id, t=title, m=message):
                        allowed = bool(on_confirm(t, m)) if on_confirm is not None else False
                        try:
                            self.answer_confirmation(rid, allowed)
                        except Exception:
                            pass

                    threading.Thread(target=_handle_confirm, daemon=True).start()
                elif ev == "done":
                    final_result = data
                elif ev == "error" and not final_result.get("text"):
                    final_result = {"route": "error", "text": data.get("error", "Error"), "logs": []}
        return final_result

    def models(self) -> dict[str, Any]:
        resp = self._session.get(
            f"{self.base_url}/models",
            headers=self._headers(),
            params={"user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    def set_model(self, model: str) -> str:
        resp = self._session.post(
            f"{self.base_url}/models",
            headers=self._headers(),
            json={"model": model, "user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return str(resp.json().get("model", model))

    def personas(self) -> dict[str, Any]:
        resp = self._session.get(
            f"{self.base_url}/personas",
            headers=self._headers(),
            params={"user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    def set_persona(self, persona_id: str) -> dict[str, Any]:
        resp = self._session.post(
            f"{self.base_url}/personas",
            headers=self._headers(),
            json={"persona_id": persona_id, "user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    def memories(self) -> list[dict[str, Any]]:
        resp = self._session.get(
            f"{self.base_url}/memories",
            headers=self._headers(),
            params={"user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return list(resp.json().get("memories", []))

    def remember(self, fact: str, category: str = "general") -> str:
        resp = self._session.post(
            f"{self.base_url}/memories",
            headers=self._headers(),
            json={"fact": fact, "category": category, "user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return str(resp.json().get("result", ""))

    def delete_memory(self, doc_id: str) -> bool:
        resp = self._session.delete(
            f"{self.base_url}/memories/{doc_id}",
            headers=self._headers(),
            params={"user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return bool(resp.json().get("deleted"))

    def history(self) -> list[list[str]]:
        resp = self._session.get(
            f"{self.base_url}/history",
            headers=self._headers(),
            params={"user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return list(resp.json().get("turns", []))

    def export_history(self, path: Optional[str] = None) -> str:
        payload: dict[str, Any] = {"user_id": self.user_id}
        if path:
            payload["path"] = path
        resp = self._session.post(
            f"{self.base_url}/history/export",
            headers=self._headers(),
            json=payload,
            timeout=10.0,
        )
        resp.raise_for_status()
        return str(resp.json().get("path", ""))

    def jobs(self) -> dict[str, Any]:
        resp = self._session.get(
            f"{self.base_url}/jobs",
            headers=self._headers(),
            params={"user_id": self.user_id},
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    def stream_events(
        self,
        on_event: Callable[[str, dict[str, Any]], None],
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        with self._session.get(
            f"{self.base_url}/events",
            headers=self._headers(),
            stream=True,
            timeout=(5.0, None),
        ) as resp:
            resp.raise_for_status()
            for raw_line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                if stop_event is not None and stop_event.is_set():
                    break
                if not raw_line:
                    continue
                msg = json.loads(raw_line)
                on_event(msg.get("event", ""), msg.get("data") or {})


def connect_or_start_daemon(
    data_root: Optional[Path] = None,
    user_id: str = "default",
    token: Optional[str] = None,
) -> tuple[DaemonAPIClient, Optional[DaemonServer]]:
    """Connect to a running daemon for data_root, or start one if none is running."""
    base = Path(data_root).resolve() if data_root is not None else data_dir()
    info_path = base / "daemon.json"
    resolved_token = (
        token
        or os.environ.get("FURINAOS_TOKEN", "").strip()
        or ensure_daemon_token(base, user_id=user_id)
    )

    if info_path.exists():
        try:
            info = json.loads(info_path.read_text(encoding="utf-8"))
            url = f"http://{info['host']}:{info['port']}"
            client = DaemonAPIClient(url, token=resolved_token, user_id=user_id)
            if client.health().get("ok"):
                return client, None
        except Exception:
            pass

    try:
        server = DaemonServer(host="127.0.0.1", port=0, data_root=base).start()
        return DaemonAPIClient(server.base_url, token=resolved_token, user_id=user_id), server
    except DaemonAlreadyRunningError:
        info = json.loads(info_path.read_text(encoding="utf-8"))
        url = f"http://{info['host']}:{info['port']}"
        return DaemonAPIClient(url, token=resolved_token, user_id=user_id), None

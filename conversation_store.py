"""Thread-safe SQLite conversation store with schema versioning and PII redaction."""

import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Optional

from guardrails import PIIRedactor
from paths import data_dir

SCHEMA_VERSION = 1


class ConversationStore:
    """Persists conversation turns in SQLite, excluding background origins from prompt history."""

    def __init__(
        self,
        db_path: Optional[Path] = None,
        retain_days: int = 0,
    ) -> None:
        self.db_path = Path(db_path) if db_path is not None else (data_dir() / "conversations.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._redactor = PIIRedactor()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        if retain_days > 0:
            self.prune_expired(retain_days)

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    user_id TEXT NOT NULL DEFAULT 'default',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    timestamp REAL NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    persona TEXT NOT NULL DEFAULT ''
                )
                """
            )
            cur.execute(
                "INSERT OR IGNORE INTO sessions (id, user_id, created_at) VALUES (?, ?, ?)",
                ("default", "default", time.time()),
            )
            self._conn.commit()

    def schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row else 0

    def append_message(
        self,
        role: str,
        content: str,
        origin: str = "user",
        model: str = "",
        persona: str = "",
        user_id: str = "default",
        session_id: str = "default",
        timestamp: Optional[float] = None,
    ) -> None:
        sanitized = self._redactor.redact(str(content))["text"]
        ts = float(timestamp if timestamp is not None else time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO messages (session_id, user_id, role, content, origin, timestamp, model, persona)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (session_id, user_id, role, sanitized, origin, ts, model, persona),
            )
            self._conn.commit()

    def append_turn(
        self,
        user_text: str,
        assistant_text: str,
        origin: str = "user",
        model: str = "",
        persona: str = "",
        user_id: str = "default",
        session_id: str = "default",
    ) -> None:
        now = time.time()
        self.append_message(
            "user",
            user_text,
            origin=origin,
            model=model,
            persona=persona,
            user_id=user_id,
            session_id=session_id,
            timestamp=now,
        )
        self.append_message(
            "assistant",
            assistant_text,
            origin=origin,
            model=model,
            persona=persona,
            user_id=user_id,
            session_id=session_id,
            timestamp=now + 0.0001,
        )

    def load_recent_user_turns(
        self, limit: int = 6, user_id: str = "default"
    ) -> list[tuple[str, str]]:
        """Return the last N user-origin (user, assistant) pairs in chronological order."""
        if limit <= 0:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, content FROM messages
                WHERE user_id = ? AND origin = 'user'
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, limit * 2),
            ).fetchall()

        chronological = list(reversed(rows))
        turns: list[tuple[str, str]] = []
        pending_user: Optional[str] = None
        for row in chronological:
            if row["role"] == "user":
                pending_user = row["content"]
            elif row["role"] == "assistant" and pending_user is not None:
                turns.append((pending_user, row["content"]))
                pending_user = None
        return turns[-limit:]

    def history(
        self,
        limit: int = 20,
        user_id: str = "default",
        include_background: bool = True,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if include_background:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, user_id, role, content, origin, timestamp, model, persona
                    FROM messages WHERE user_id = ?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (user_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, user_id, role, content, origin, timestamp, model, persona
                    FROM messages WHERE user_id = ? AND origin = 'user'
                    ORDER BY id DESC LIMIT ?
                    """,
                    (user_id, limit),
                ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def clear(self, user_id: str = "default") -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM messages WHERE user_id = ?", (user_id,)
            )
            self._conn.commit()
            return cur.rowcount

    def export_json(
        self, output_path: Optional[Path] = None, user_id: str = "default"
    ) -> str:
        items = self.history(limit=100000, user_id=user_id, include_background=True)
        payload = json.dumps(items, indent=2)
        if output_path is not None:
            Path(output_path).write_text(payload, encoding="utf-8")
        return payload

    def prune_expired(self, retain_days: int) -> int:
        if retain_days <= 0:
            return 0
        cutoff = time.time() - (retain_days * 86400)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM messages WHERE timestamp < ?", (cutoff,)
            )
            self._conn.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()

"""Stage 5B: Readability-style web page reader with egress gate and per-user offline cache."""

from __future__ import annotations

from datetime import datetime, timezone
import html
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Optional
from urllib.parse import urlparse

from core.egress import EgressBlockedError, EgressGate, SsrfBlockedError
from core.sanitize import sanitize_html, sanitize_text

DEFAULT_MAX_PAGE_BYTES = 512 * 1024  # 512 KB
_ALLOWED_CONTENT_TYPE_PREFIXES = (
    "text/",
    "application/xhtml+xml",
    "application/json",
    "application/xml",
)


def extract_readable_text(raw: str, content_type: str = "text/html") -> tuple[str, str]:
    """Extract (title, clean_text) from HTML or plain text."""
    title, text, _ = extract_readable_with_meta(raw, content_type=content_type)
    return title, text


def extract_readable_with_meta(raw: str, content_type: str = "text/html") -> tuple[str, str, int]:
    """Extract (title, clean_text, removed_hidden_count) from HTML or plain text."""
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in ("text/plain", "application/json", "application/xml", "text/xml"):
        return "", sanitize_text(raw).strip(), 0
    res = sanitize_html(raw)
    return res["title"], res["text"], int(res["removed_hidden"])


class WebPageCache:
    """Per-user SQLite cache of fetched web pages for offline reading."""

    def __init__(self, user_root: Path | str) -> None:
        self.db_path = Path(user_root) / "web_cache.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS web_pages (
                    url TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def put(self, url: str, title: str, content: str, content_type: str, fetched_at: Optional[float] = None) -> None:
        ts = float(fetched_at if fetched_at is not None else time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO web_pages (url, title, content, content_type, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    title=excluded.title,
                    content=excluded.content,
                    content_type=excluded.content_type,
                    fetched_at=excluded.fetched_at
                """,
                (url, title, content, content_type, ts),
            )
            self._conn.commit()

    def get(self, url: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT url, title, content, content_type, fetched_at FROM web_pages WHERE url = ?",
                (url,),
            ).fetchone()
        if row is None:
            return None
        return dict(row)

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT url, title, content, content_type, fetched_at FROM web_pages ORDER BY fetched_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def _format_page(url: str, title: str, content: str, fetched_at: float, cached_offline: bool = False) -> str:
    iso_ts = datetime.fromtimestamp(fetched_at, tz=timezone.utc).isoformat()
    header = [f"URL: {url}"]
    if title:
        header.insert(0, f"Title: {title}")
    if cached_offline:
        header.append(f"Source: [cached offline at {iso_ts}]")
    else:
        header.append(f"Fetched: {iso_ts}")
    return "\n".join(header) + "\n\n" + content


def fetch_page(
    url: str,
    *,
    egress: EgressGate,
    cache: Optional[WebPageCache] = None,
    max_bytes: int = DEFAULT_MAX_PAGE_BYTES,
    timeout: float = 12.0,
    summarize_fn: Optional[Any] = None,
    ctx_len: int = 4096,
    summarize_threshold: int = 16000,
) -> str:
    """Fetch a web page through EgressGate with size/type caps and offline cache fallback."""
    target = (url or "").strip()
    parsed = urlparse(target)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return f"Error: Invalid URL '{target}'; expected http:// or https://."

    # In offline mode, serve from per-user cache first without any network attempt.
    if egress.mode == "offline":
        if cache is not None:
            cached = cache.get(target)
            if cached is not None:
                return _format_page(
                    target,
                    cached["title"],
                    cached["content"],
                    cached["fetched_at"],
                    cached_offline=True,
                )
        try:
            egress.check(purpose="fetch_page", url=target)
        except SsrfBlockedError as e:
            return f"Blocked by network safety policy: address not allowed ({e})"
        except EgressBlockedError as e:
            return f"Blocked by offline mode: {e}"

    try:
        resp = egress.safe_get(
            target,
            purpose="fetch_page",
            timeout=timeout,
            stream=True,
            headers={"User-Agent": "FurinaOS-WebReader/1.0"},
        )
    except SsrfBlockedError as e:
        return f"Blocked by network safety policy: address not allowed ({e})"
    except EgressBlockedError as e:
        if cache is not None:
            cached = cache.get(target)
            if cached is not None:
                return _format_page(
                    target,
                    cached["title"],
                    cached["content"],
                    cached["fetched_at"],
                    cached_offline=True,
                )
        return f"Blocked by offline mode: {e}"
    except Exception as e:
        if cache is not None:
            cached = cache.get(target)
            if cached is not None:
                return _format_page(
                    target,
                    cached["title"],
                    cached["content"],
                    cached["fetched_at"],
                    cached_offline=True,
                )
        return f"Error fetching page '{target}': {e}"

    try:
        if resp.status_code >= 400:
            return f"Error fetching page '{target}': HTTP {resp.status_code}"
        ct = (resp.headers.get("Content-Type") or "text/html").split(";", 1)[0].strip().lower()
        if not any(ct.startswith(prefix) for prefix in _ALLOWED_CONTENT_TYPE_PREFIXES):
            return f"Error: Unsupported content-type '{ct}' for '{target}' (binary content rejected)."

        chunks: list[bytes] = []
        total = 0
        truncated = False
        for chunk in resp.iter_content(chunk_size=16384):
            if not chunk:
                continue
            remaining = max_bytes - total
            if remaining <= 0:
                truncated = True
                break
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining])
                total += remaining
                truncated = True
                break
            chunks.append(chunk)
            total += len(chunk)
        raw_bytes = b"".join(chunks)
        encoding = resp.encoding or "utf-8"
        raw_text = raw_bytes.decode(encoding, errors="replace")
    finally:
        resp.close()

    title, text, removed_hidden = extract_readable_with_meta(raw_text, content_type=ct)
    if truncated:
        text = text[: max_bytes - 256] + "\n\n[truncated at size cap]"
    if summarize_fn is not None and len(text) > summarize_threshold:
        from core.summarize import summarize_items

        chunk_size = max(1000, (int(ctx_len) - 512) * 3)
        chunks_in = [
            {"id": f"{target}#part-{idx + 1}", "text": text[i : i + chunk_size]}
            for idx, i in enumerate(range(0, len(text), chunk_size))
        ]
        text = summarize_items(chunks_in, summarize_fn, ctx_len=ctx_len)
    now = time.time()
    if cache is not None:
        cache.put(target, title, text, ct, fetched_at=now)
    formatted = _format_page(target, title, text, now, cached_offline=False)
    if removed_hidden > 0:
        formatted = f"[{removed_hidden} hidden elements removed]\n" + formatted
    return formatted

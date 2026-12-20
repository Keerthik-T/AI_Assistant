"""Stage 5E: Research job runner (RSS/sites with budgets) and offline digest reader."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Optional
import xml.etree.ElementTree as ET

from core.egress import EgressGate
from core.web_reader import extract_readable_text


def _format_age(seconds: float) -> str:
    secs = max(0, int(seconds))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60}s"
    hours = secs // 3600
    mins = (secs % 3600) // 60
    return f"{hours}h {mins}m"


def _parse_feed_or_html(url: str, text: str, content_type: str, max_items: int) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if "xml" in content_type or text.lstrip().startswith("<?xml") or "<rss" in text[:400] or "<feed" in text[:400]:
        try:
            root = ET.fromstring(text)
            for node in root.findall(".//item") + root.findall(".//{http://www.w3.org/2005/Atom}entry"):
                title = (
                    node.findtext("title")
                    or node.findtext("{http://www.w3.org/2005/Atom}title")
                    or "(untitled)"
                ).strip()
                link = (
                    node.findtext("link")
                    or (node.find("{http://www.w3.org/2005/Atom}link").attrib.get("href", "") if node.find("{http://www.w3.org/2005/Atom}link") is not None else "")
                    or url
                ).strip()
                desc = (
                    node.findtext("description")
                    or node.findtext("{http://www.w3.org/2005/Atom}summary")
                    or ""
                ).strip()
                _, clean_desc = extract_readable_text(desc, content_type="text/html")
                items.append({"title": title, "url": link, "source": url, "summary": clean_desc[:400]})
                if len(items) >= max_items:
                    break
            if items:
                return items
        except ET.ParseError:
            pass

    title, clean = extract_readable_text(text, content_type=content_type)
    items.append({"title": title or url, "url": url, "source": url, "summary": clean[:400]})
    return items[:max_items]


class ResearchStore:
    """Per-user store for research digests and raw fetched items."""

    def __init__(self, user_root: Path | str) -> None:
        self.user_root = Path(user_root)
        self.db_path = self.user_root / "research.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS research_digests (
                    topic TEXT PRIMARY KEY,
                    digest_md TEXT NOT NULL,
                    items_json TEXT NOT NULL,
                    sources_json TEXT NOT NULL,
                    fetched_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def run_research(
        self,
        topic: str,
        sources: Iterable[str],
        *,
        budgets: Optional[dict[str, Any]] = None,
        egress: Optional[EgressGate] = None,
    ) -> dict[str, Any]:
        gate = egress or EgressGate()
        b = budgets or {}
        max_sources = max(1, int(b.get("max_sources", 5)))
        max_items = max(1, int(b.get("max_items", 10)))

        src_list = [str(s).strip() for s in (sources or []) if str(s).strip()][:max_sources]
        collected: list[dict[str, str]] = []
        for src in src_list:
            if len(collected) >= max_items:
                break
            gate.check(purpose="research", url=src)
            resp = gate.get(src, purpose="research", timeout=10.0)
            resp.raise_for_status()
            ct = (resp.headers.get("Content-Type") or "text/html").lower()
            remaining = max_items - len(collected)
            collected.extend(_parse_feed_or_html(src, resp.text, ct, remaining))

        now = time.time()
        iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
        lines = [f"# Research Digest: {topic}", f"Fetched: {iso}", f"Sources: {', '.join(src_list)}", ""]
        for i, it in enumerate(collected, 1):
            lines.append(f"{i}. **{it['title']}** ({it['source']} -> {it['url']})\n   {it['summary']}")
        digest_md = "\n".join(lines)

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO research_digests (topic, digest_md, items_json, sources_json, fetched_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(topic) DO UPDATE SET
                    digest_md=excluded.digest_md,
                    items_json=excluded.items_json,
                    sources_json=excluded.sources_json,
                    fetched_at=excluded.fetched_at
                """,
                (topic, digest_md, json.dumps(collected), json.dumps(src_list), now),
            )
            self._conn.commit()
        return {"topic": topic, "items": len(collected), "sources": src_list, "fetched_at": now}

    def get_digest(self, topic: str = "") -> str:
        with self._lock:
            if topic:
                rows = self._conn.execute(
                    "SELECT * FROM research_digests WHERE topic = ?",
                    (topic,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM research_digests ORDER BY fetched_at DESC LIMIT 10"
                ).fetchall()
        if not rows:
            return f"No stored research digests found{f' for topic {topic!r}' if topic else ''}."
        now = time.time()
        out: list[str] = []
        for r in rows:
            age_str = _format_age(now - float(r["fetched_at"]))
            out.append(f"[Topic: {r['topic']} | Age: {age_str}]\n{r['digest_md']}")
        return "\n\n---\n\n".join(out)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def save_note(user_root: Path | str, title: str, content: str) -> str:
    """Save a markdown note under <user_root>/notes/ and index it in UnifiedIndex."""
    root = Path(user_root)
    notes_dir = root / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", (title or "note").strip()).strip("_") or "note"
    if not safe_name.endswith(".md"):
        safe_name += ".md"
    target = notes_dir / safe_name
    target.write_text(f"# {title}\n\n{content}\n", encoding="utf-8")

    from core.unified_index import UnifiedIndex

    idx = UnifiedIndex(root)
    try:
        idx.upsert(
            f"notes:{target.resolve()}",
            source="notes",
            uri=str(target.resolve()),
            title=title or safe_name,
            body=content,
            trust="trusted",
        )
    finally:
        idx.close()
    return f"Saved note '{safe_name}'."

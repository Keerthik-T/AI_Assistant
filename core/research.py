"""WP-A5 / Stage 5E: Hardened research job runner (robots.txt, budgets, partial failure isolation) and offline digest reader."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Optional
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser
import xml.etree.ElementTree as ET

from core.egress import EgressBlockedError, EgressGate, is_trusted_host
from core.web_reader import DEFAULT_MAX_PAGE_BYTES, extract_readable_text

_ALLOWED_CONTENT_TYPE_PREFIXES = (
    "text/",
    "application/xhtml+xml",
    "application/rss+xml",
    "application/atom+xml",
    "application/xml",
    "application/json",
)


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
                atom_link = node.find("{http://www.w3.org/2005/Atom}link")
                link = (
                    node.findtext("link")
                    or (atom_link.attrib.get("href", "") if atom_link is not None else "")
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


def _check_robots_allowed(src: str, gate: EgressGate, cache: dict[str, Optional[RobotFileParser]]) -> bool:
    parsed = urlparse(src)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if origin not in cache:
        robots_url = f"{origin}/robots.txt"
        rp = RobotFileParser()
        try:
            resp = gate.safe_get(robots_url, purpose="research", timeout=5.0)
            try:
                if resp.status_code == 200:
                    rp.parse(resp.text.splitlines())
                    cache[origin] = rp
                else:
                    cache[origin] = None
            finally:
                resp.close()
        except Exception:
            cache[origin] = None
    parser = cache[origin]
    if parser is None:
        return True
    return parser.can_fetch("FurinaOS-Research", src)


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
        summarize_fn: Optional[Any] = None,
        ctx_len: int = 4096,
    ) -> dict[str, Any]:
        gate = egress or EgressGate()
        b = budgets or {}
        max_sources = max(1, int(b.get("max_sources", 5)))
        max_items = max(1, int(b.get("max_items", 10)))
        max_bytes = max(4096, int(b.get("max_bytes", DEFAULT_MAX_PAGE_BYTES)))
        host_delay = float(b.get("host_delay", 0.0) or 0.0)

        src_list = [str(s).strip() for s in (sources or []) if str(s).strip()][:max_sources]
        if gate.mode == "offline" and not any(is_trusted_host(s, gate.trusted_hosts) for s in src_list):
            return {
                "topic": topic,
                "status": "skipped_offline",
                "items": 0,
                "sources": src_list,
                "source_results": [],
            }

        collected: list[dict[str, str]] = []
        source_results: list[dict[str, str]] = []
        seen_hashes: set[str] = set()
        robots_cache: dict[str, Optional[RobotFileParser]] = {}
        last_host_fetch: dict[str, float] = {}

        for src in src_list:
            if len(collected) >= max_items:
                break
            url_hash = hashlib.sha256(src.encode("utf-8")).hexdigest()
            if url_hash in seen_hashes:
                continue
            seen_hashes.add(url_hash)

            host = urlparse(src).netloc
            if host_delay > 0 and host in last_host_fetch:
                elapsed = time.monotonic() - last_host_fetch[host]
                if elapsed < host_delay:
                    time.sleep(host_delay - elapsed)

            try:
                if not _check_robots_allowed(src, gate, robots_cache):
                    source_results.append({"url": src, "status": "blocked", "detail": "robots.txt disallow"})
                    continue
                resp = gate.safe_get(src, purpose="research", timeout=10.0, stream=True)
                last_host_fetch[host] = time.monotonic()
                try:
                    if resp.status_code >= 400:
                        source_results.append({"url": src, "status": "error", "detail": f"HTTP {resp.status_code}"})
                        continue
                    ct = (resp.headers.get("Content-Type") or "text/html").split(";", 1)[0].strip().lower()
                    if not any(ct.startswith(prefix) for prefix in _ALLOWED_CONTENT_TYPE_PREFIXES):
                        source_results.append({"url": src, "status": "blocked", "detail": f"unsupported content-type {ct}"})
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_content(chunk_size=16384):
                        if not chunk:
                            continue
                        rem = max_bytes - total
                        if rem <= 0:
                            break
                        chunks.append(chunk[:rem])
                        total += min(len(chunk), rem)
                    body_text = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                finally:
                    resp.close()

                remaining = max_items - len(collected)
                parsed_items = _parse_feed_or_html(src, body_text, ct, remaining)
                now_iso = datetime.now(timezone.utc).isoformat()
                for it in parsed_items:
                    it["fetched_at"] = now_iso
                collected.extend(parsed_items)
                source_results.append({"url": src, "status": "ok", "detail": f"{len(parsed_items)} items"})
            except EgressBlockedError as e:
                source_results.append({"url": src, "status": "blocked", "detail": str(e)})
            except Exception as e:
                source_results.append({"url": src, "status": "error", "detail": str(e)})

        ok_count = sum(1 for r in source_results if r["status"] == "ok")
        error_count = sum(1 for r in source_results if r["status"] == "error")
        blocked_count = sum(1 for r in source_results if r["status"] == "blocked")

        if ok_count == 0:
            return {
                "topic": topic,
                "status": "failed",
                "ok_count": 0,
                "error_count": error_count,
                "blocked_count": blocked_count,
                "items": 0,
                "sources": src_list,
                "source_results": source_results,
            }

        status = "partial" if (error_count > 0 or blocked_count > 0) else "ok"

        now = time.time()
        iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
        lines = [f"# Research Digest: {topic}", f"Fetched: {iso}", f"Sources: {', '.join(src_list)}", ""]
        if summarize_fn is not None and collected:
            from core.summarize import summarize_items

            summary_block = summarize_items(
                [
                    {"id": it["url"], "text": f"{it['title']} (fetched_at={it.get('fetched_at', iso)}): {it['summary']}"}
                    for it in collected
                ],
                summarize_fn,
                ctx_len=ctx_len,
            )
            lines.append(summary_block)
            lines.append("")
        for i, it in enumerate(collected, 1):
            lines.append(
                f"{i}. **{it['title']}** (source={it['source']} url={it['url']} fetched_at={it.get('fetched_at', iso)})\n"
                f"   {it['summary']}"
            )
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

        # Index fetched items into UnifiedIndex (source=news, trust=untrusted)
        try:
            from core.unified_index import UnifiedIndex

            idx = UnifiedIndex(self.user_root)
            try:
                for it in collected:
                    did = f"news:{hashlib.sha256(it['url'].encode('utf-8')).hexdigest()[:16]}"
                    idx.upsert(
                        did,
                        source="news",
                        uri=it["url"],
                        title=it["title"],
                        body=it["summary"],
                        fetched_at=now,
                        trust="untrusted",
                    )
            finally:
                idx.close()
        except Exception:
            pass

        return {
            "topic": topic,
            "status": status,
            "ok_count": ok_count,
            "error_count": error_count,
            "blocked_count": blocked_count,
            "items": len(collected),
            "sources": src_list,
            "source_results": source_results,
            "fetched_at": now,
        }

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


def list_research_topics(user_root: Path | str) -> list[dict[str, Any]]:
    p = Path(user_root) / "research_topics.json"
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def add_research_topic(
    user_root: Path | str,
    topic: str,
    sources: list[str],
    schedule: str = "",
    user_id: str = "default",
) -> dict[str, Any]:
    root = Path(user_root)
    root.mkdir(parents=True, exist_ok=True)
    p = root / "research_topics.json"
    topics = [t for t in list_research_topics(root) if t.get("topic") != topic]
    entry = {"topic": topic, "sources": list(sources or []), "schedule": schedule}
    topics.append(entry)
    p.write_text(json.dumps(topics, indent=2), encoding="utf-8")

    if schedule:
        from core.jobs import JobStore

        data_root = root.parent.parent if root.parent.name == "users" else None
        store = JobStore(db_path=(data_root / "jobs.db") if data_root else None)
        try:
            jid = store.create_job(
                kind="research",
                params={"topic": topic, "sources": list(sources or [])},
                grants=["risk:safe", "net:allow"],
                user_id=user_id,
                schedule_cron=schedule,
            )
            entry["job_id"] = jid
        finally:
            store.close()
    return entry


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

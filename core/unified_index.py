"""Stage 5C: Unified per-user local FTS5 index with provenance, trust labels, and secret denylist."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Optional

from core.projects import _is_secret_file

_TEXT_EXTS = frozenset(
    {
        ".md",
        ".txt",
        ".py",
        ".js",
        ".ts",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
        ".rst",
        ".html",
        ".htm",
    }
)
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


class UnifiedIndex:
    """Per-user SQLite FTS5 index across notes, files, mail, projects, and cached web pages."""

    def __init__(self, user_root: Path | str) -> None:
        self.user_root = Path(user_root)
        self.db_path = self.user_root / "unified_index.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS unified_docs (
                    doc_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    uri TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    trust TEXT NOT NULL,
                    content_hash TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS unified_docs_fts USING fts5(
                    doc_id UNINDEXED,
                    source,
                    uri,
                    title,
                    body
                )
                """
            )
            self._conn.commit()

    def upsert(
        self,
        doc_id: str,
        *,
        source: str,
        uri: str,
        title: str,
        body: str,
        fetched_at: Optional[float] = None,
        trust: str = "trusted",
    ) -> bool:
        """Insert or update a document incrementally. Returns True if changed."""
        ts = float(fetched_at if fetched_at is not None else time.time())
        norm_trust = "untrusted" if str(trust).lower() == "untrusted" else "trusted"
        digest = hashlib.sha256(f"{source}\0{uri}\0{title}\0{body}\0{norm_trust}".encode("utf-8", errors="ignore")).hexdigest()
        with self._lock:
            row = self._conn.execute(
                "SELECT content_hash FROM unified_docs WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            if row is not None and row["content_hash"] == digest:
                return False
            self._conn.execute(
                """
                INSERT INTO unified_docs (doc_id, source, uri, title, body, fetched_at, trust, content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    source=excluded.source,
                    uri=excluded.uri,
                    title=excluded.title,
                    body=excluded.body,
                    fetched_at=excluded.fetched_at,
                    trust=excluded.trust,
                    content_hash=excluded.content_hash
                """,
                (doc_id, source, uri, title, body, ts, norm_trust, digest),
            )
            self._conn.execute("DELETE FROM unified_docs_fts WHERE doc_id = ?", (doc_id,))
            self._conn.execute(
                "INSERT INTO unified_docs_fts (doc_id, source, uri, title, body) VALUES (?, ?, ?, ?, ?)",
                (doc_id, source, uri, title, body),
            )
            self._conn.commit()
        return True

    def search(
        self,
        query: str,
        *,
        source: Optional[str] = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Search unified index using FTS5 with provenance and trust labels."""
        tokens = _FTS_TOKEN_RE.findall(query or "")
        if not tokens:
            return []
        fts_query = " ".join(f'"{t}"' for t in tokens[:12])
        sql = (
            "SELECT d.doc_id, d.source, d.uri, d.title, d.body, d.fetched_at, d.trust "
            "FROM unified_docs_fts f "
            "JOIN unified_docs d ON d.doc_id = f.doc_id "
            "WHERE unified_docs_fts MATCH ? "
        )
        params: list[Any] = [fts_query]
        if source:
            sql += "AND d.source = ? "
            params.append(source)
        sql += "ORDER BY bm25(unified_docs_fts) LIMIT ?"
        params.append(max(1, int(limit)))

        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            body_txt = r["body"] or ""
            snippet = body_txt[:280].replace("\n", " ").strip()
            results.append(
                {
                    "doc_id": r["doc_id"],
                    "source": r["source"],
                    "uri": r["uri"],
                    "title": r["title"],
                    "snippet": snippet,
                    "fetched_at": r["fetched_at"],
                    "trust": r["trust"],
                }
            )
        return results

    def sync_paths(self, paths: Iterable[Path | str], source: str = "notes", trust: str = "trusted") -> int:
        """Incrementally index text files under paths, enforcing the secret denylist."""
        indexed = 0
        for raw in paths:
            root = Path(raw).expanduser()
            if not root.exists():
                continue
            candidates = [root] if root.is_file() else list(root.rglob("*"))
            for p in candidates:
                if not p.is_file():
                    continue
                try:
                    rel = p.relative_to(root) if root.is_dir() else Path(p.name)
                except Exception:
                    rel = Path(p.name)
                if _is_secret_file(rel) or _is_secret_file(Path(p.name)):
                    continue
                if p.suffix.lower() not in _TEXT_EXTS:
                    continue
                try:
                    text = p.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                if not text.strip():
                    continue
                doc_id = f"{source}:{p.resolve()}"
                if self.upsert(
                    doc_id,
                    source=source,
                    uri=str(p.resolve()),
                    title=p.name,
                    body=text[:20000],
                    fetched_at=p.stat().st_mtime,
                    trust=trust,
                ):
                    indexed += 1
        return indexed

    def sync_web_cache(self) -> int:
        """Sync cached web pages from WebPageCache as untrusted."""
        from core.web_reader import WebPageCache

        cache = WebPageCache(self.user_root)
        indexed = 0
        try:
            for row in cache.list_recent(limit=200):
                if self.upsert(
                    f"web_cache:{row['url']}",
                    source="web_cache",
                    uri=row["url"],
                    title=row.get("title") or row["url"],
                    body=row.get("content") or "",
                    fetched_at=row.get("fetched_at"),
                    trust="untrusted",
                ):
                    indexed += 1
        finally:
            cache.close()
        return indexed

    def sync_all(self, paths: Optional[Iterable[Path | str]] = None) -> dict[str, int]:
        """Run incremental sync across paths, web_cache, and registered projects."""
        counts: dict[str, int] = {"notes": 0, "web_cache": 0, "projects": 0}
        if paths:
            counts["notes"] = self.sync_paths(paths, source="notes", trust="trusted")
        counts["web_cache"] = self.sync_web_cache()
        try:
            from core.projects import ProjectRegistry

            proj_paths = [spec.path for spec in ProjectRegistry().list_all() if Path(spec.path).exists()]
            if proj_paths:
                counts["projects"] = self.sync_paths(proj_paths, source="projects", trust="trusted")
        except Exception:
            pass
        return counts

    def close(self) -> None:
        with self._lock:
            self._conn.close()

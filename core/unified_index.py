"""WP-A3 / Stage 5C: Unified per-user local FTS5 + vector RRF index with provenance and secret denylist."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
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
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "need",
        "of",
        "often",
        "on",
        "or",
        "the",
        "to",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "with",
        "you",
        "your",
    }
)

_EXTENDED_SECRET_GLOBS = (
    "cred*",
    "secret*",
    "token*",
    "*.kdbx",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "*.pem",
    "*.key",
    "*.p12",
)
_EXTENDED_SECRET_DIRS = frozenset({".aws", ".ssh"})


def _is_unified_secret(rel_path: Path) -> bool:
    if _is_secret_file(rel_path):
        return True
    parts_lower = [p.lower() for p in rel_path.parts]
    if any(p in _EXTENDED_SECRET_DIRS for p in parts_lower):
        return True
    name_lower = rel_path.name.lower()
    for pat in _EXTENDED_SECRET_GLOBS:
        if fnmatch.fnmatch(name_lower, pat):
            return True
    return False


def _build_index_embedder(cfg: Optional[dict] = None, embedding_provider: Any = None) -> tuple[str, Any]:
    try:
        from config_loader import get_config
        from providers.embeddings import build_embedding_function

        active_cfg = cfg or get_config()
        return build_embedding_function(active_cfg, provider=embedding_provider)
    except Exception:
        from providers.embeddings import LocalHashEmbeddingFunction

        return "local_hash", LocalHashEmbeddingFunction()


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class UnifiedIndex:
    """Per-user SQLite FTS5 + vector RRF index across notes, files, mail, projects, news, and web cache."""

    def __init__(
        self,
        user_root: Path | str,
        enabled_sources: Optional[set[str]] = None,
        cfg: Optional[dict[str, Any]] = None,
        embedding_provider: Any = None,
    ) -> None:
        self.user_root = Path(user_root)
        self.enabled_sources = set(enabled_sources) if enabled_sources is not None else None
        self.embedding_model_id, self._embedding_fn = _build_index_embedder(
            cfg=cfg, embedding_provider=embedding_provider
        )
        self.db_path = self.user_root / "unified_index.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS unified_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                INSERT OR IGNORE INTO unified_meta (key, value) VALUES ('embedding_model_id', ?)
                """,
                (self.embedding_model_id,),
            )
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
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS unified_vectors (
                    doc_id TEXT PRIMARY KEY,
                    vec_json TEXT NOT NULL
                )
                """
            )
            self._conn.commit()

    def get_meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM unified_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def _embed(self, text: str) -> Optional[list[float]]:
        try:
            vecs = self._embedding_fn([text])
            if vecs:
                return [float(x) for x in vecs[0]]
        except Exception:
            pass
        return None

    def re_embed(self, cfg: Optional[dict[str, Any]] = None, embedding_provider: Any = None) -> int:
        if cfg is not None or embedding_provider is not None:
            self.embedding_model_id, self._embedding_fn = _build_index_embedder(
                cfg=cfg, embedding_provider=embedding_provider
            )
        with self._lock:
            rows = self._conn.execute("SELECT doc_id, title, body FROM unified_docs").fetchall()
        updated = 0
        for r in rows:
            vec = self._embed(f"{r['title']}\n{(r['body'] or '')[:2000]}")
            if vec is not None:
                with self._lock:
                    self._conn.execute(
                        """
                        INSERT INTO unified_vectors (doc_id, vec_json) VALUES (?, ?)
                        ON CONFLICT(doc_id) DO UPDATE SET vec_json=excluded.vec_json
                        """,
                        (r["doc_id"], json.dumps(vec)),
                    )
                    updated += 1
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO unified_meta (key, value) VALUES ('embedding_model_id', ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (self.embedding_model_id,),
            )
            self._conn.commit()
        return updated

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
        digest = hashlib.sha256(
            f"{source}\0{uri}\0{title}\0{body}\0{norm_trust}".encode("utf-8", errors="ignore")
        ).hexdigest()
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
            vec = self._embed(f"{title}\n{body[:2000]}")
            if vec is not None:
                self._conn.execute(
                    """
                    INSERT INTO unified_vectors (doc_id, vec_json) VALUES (?, ?)
                    ON CONFLICT(doc_id) DO UPDATE SET vec_json=excluded.vec_json
                    """,
                    (doc_id, json.dumps(vec)),
                )
            self._conn.commit()

    def get_meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM unified_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def _embed(self, text: str) -> Optional[list[float]]:
        try:
            vecs = self._embedding_fn([text])
            if vecs:
                return [float(x) for x in vecs[0]]
        except Exception:
            pass
        return None

    def re_embed(self, cfg: Optional[dict[str, Any]] = None, embedding_provider: Any = None) -> int:
        if cfg is not None or embedding_provider is not None:
            self.embedding_model_id, self._embedding_fn = _build_index_embedder(
                cfg=cfg, embedding_provider=embedding_provider
            )
        with self._lock:
            rows = self._conn.execute("SELECT doc_id, title, body FROM unified_docs").fetchall()
        updated = 0
        for r in rows:
            vec = self._embed(f"{r['title']}\n{(r['body'] or '')[:2000]}")
            if vec is not None:
                with self._lock:
                    self._conn.execute(
                        """
                        INSERT INTO unified_vectors (doc_id, vec_json) VALUES (?, ?)
                        ON CONFLICT(doc_id) DO UPDATE SET vec_json=excluded.vec_json
                        """,
                        (r["doc_id"], json.dumps(vec)),
                    )
                    updated += 1
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO unified_meta (key, value) VALUES ('embedding_model_id', ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (self.embedding_model_id,),
            )
            self._conn.commit()
        return updated
        return True

    def delete(self, doc_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM unified_docs WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM unified_docs_fts WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM unified_vectors WHERE doc_id = ?", (doc_id,))
            self._conn.commit()

    def get_meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM unified_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def _embed(self, text: str) -> Optional[list[float]]:
        try:
            vecs = self._embedding_fn([text])
            if vecs:
                return [float(x) for x in vecs[0]]
        except Exception:
            pass
        return None

    def re_embed(self, cfg: Optional[dict[str, Any]] = None, embedding_provider: Any = None) -> int:
        if cfg is not None or embedding_provider is not None:
            self.embedding_model_id, self._embedding_fn = _build_index_embedder(
                cfg=cfg, embedding_provider=embedding_provider
            )
        with self._lock:
            rows = self._conn.execute("SELECT doc_id, title, body FROM unified_docs").fetchall()
        updated = 0
        for r in rows:
            vec = self._embed(f"{r['title']}\n{(r['body'] or '')[:2000]}")
            if vec is not None:
                with self._lock:
                    self._conn.execute(
                        """
                        INSERT INTO unified_vectors (doc_id, vec_json) VALUES (?, ?)
                        ON CONFLICT(doc_id) DO UPDATE SET vec_json=excluded.vec_json
                        """,
                        (r["doc_id"], json.dumps(vec)),
                    )
                    updated += 1
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO unified_meta (key, value) VALUES ('embedding_model_id', ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (self.embedding_model_id,),
            )
            self._conn.commit()
        return updated

    def search(
        self,
        query: str,
        *,
        source: Optional[str] = None,
        since: Optional[float] = None,
        enabled_sources: Optional[set[str]] = None,
        limit: int = 8,
        mode: str = "hybrid",
    ) -> list[dict[str, Any]]:
        """Search unified index with OR/BM25 + vector reciprocal rank fusion."""
        raw_tokens = [t.lower() for t in _FTS_TOKEN_RE.findall(query or "")]
        terms = [t for t in raw_tokens if t not in _STOPWORDS]
        if not terms:
            terms = raw_tokens
        if not terms:
            return []

        cap = min(8, max(1, int(limit)))
        active_sources = enabled_sources if enabled_sources is not None else self.enabled_sources

        # Build FTS5 OR query with prefix matching for terms >= 4 chars
        fts_parts = [f'"{t}"*' if len(t) >= 4 else f'"{t}"' for t in terms[:12]]
        fts_query = " OR ".join(fts_parts)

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
        if since is not None:
            sql += "AND d.fetched_at >= ? "
            params.append(float(since))
        sql += "ORDER BY bm25(unified_docs_fts) ASC LIMIT 30"

        with self._lock:
            bm25_rows = (
                self._conn.execute(sql, tuple(params)).fetchall()
                if mode in ("hybrid", "bm25")
                else []
            )

            # Vector search fallback/fusion
            q_vec = self._embed(" ".join(terms)) if mode in ("hybrid", "vector") else None
            vec_rows: list[tuple[float, sqlite3.Row]] = []
            if q_vec is not None:
                v_sql = (
                    "SELECT d.doc_id, d.source, d.uri, d.title, d.body, d.fetched_at, d.trust, v.vec_json "
                    "FROM unified_docs d JOIN unified_vectors v ON d.doc_id = v.doc_id WHERE 1=1 "
                )
                v_params: list[Any] = []
                if source:
                    v_sql += "AND d.source = ? "
                    v_params.append(source)
                if since is not None:
                    v_sql += "AND d.fetched_at >= ? "
                    v_params.append(float(since))
                for r in self._conn.execute(v_sql, tuple(v_params)).fetchall():
                    if active_sources is not None and r["source"] not in active_sources:
                        continue
                    try:
                        sim = _cosine(q_vec, json.loads(r["vec_json"]))
                        if sim > 0.0:
                            vec_rows.append((sim, r))
                    except Exception:
                        continue
                vec_rows.sort(key=lambda pair: pair[0], reverse=True)

        docs_by_id: dict[str, sqlite3.Row] = {}
        rrf_scores: dict[str, float] = {}

        bm25_rank = 0
        for r in bm25_rows:
            if active_sources is not None and r["source"] not in active_sources:
                continue
            bm25_rank += 1
            did = r["doc_id"]
            docs_by_id[did] = r
            # Weight BM25 slightly higher than hash-vector tie-breaker
            rrf_scores[did] = rrf_scores.get(did, 0.0) + (2.0 / (60 + bm25_rank))

        for v_rank, (sim, r) in enumerate(vec_rows[:20], 1):
            did = r["doc_id"]
            if mode == "hybrid" and did not in docs_by_id and sim < 0.25:
                continue
            docs_by_id.setdefault(did, r)
            rrf_scores[did] = rrf_scores.get(did, 0.0) + (1.0 / (60 + v_rank))

        # Only return docs that matched BM25 or had meaningful vector match; rank by RRF
        ranked_ids = sorted(rrf_scores.keys(), key=lambda did: rrf_scores[did], reverse=True)[:cap]
        results: list[dict[str, Any]] = []
        for did in ranked_ids:
            r = docs_by_id[did]
            body_txt = r["body"] or ""
            results.append(
                {
                    "doc_id": r["doc_id"],
                    "source": r["source"],
                    "uri": r["uri"],
                    "title": r["title"],
                    "snippet": body_txt[:280].replace("\n", " ").strip(),
                    "fetched_at": r["fetched_at"],
                    "trust": r["trust"],
                }
            )
        return results

    def sync_paths(self, paths: Iterable[Path | str], source: str = "notes", trust: str = "trusted") -> int:
        """Incrementally index text files under paths, enforcing the extended secret denylist."""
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
                if _is_unified_secret(rel) or _is_unified_secret(Path(p.name)):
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

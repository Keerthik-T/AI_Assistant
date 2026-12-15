"""Idempotent incremental knowledge base indexer for ChromaDB."""

import hashlib
import logging
from pathlib import Path
from typing import Any, Optional

from config_loader import get_config
from paths import knowledge_dir

logger = logging.getLogger("furinaos")


class KnowledgeIndexer:
    """Syncs .txt/.md files from knowledge_dir into a ChromaDB collection by file hash."""

    def __init__(
        self,
        collection: Any,
        kb_dir: Optional[Path] = None,
        max_chunk_chars: int = 1200,
    ) -> None:
        self.collection = collection
        self.kb_dir = Path(kb_dir) if kb_dir is not None else knowledge_dir(get_config())
        self.max_chunk_chars = int(max_chunk_chars)

    @staticmethod
    def _file_hash(content: str) -> str:
        return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]

    def _chunk_text(self, content: str) -> list[str]:
        paragraphs = [p.strip() for p in content.split("\n\n") if p.strip()]
        chunks: list[str] = []
        for para in paragraphs:
            if len(para) <= self.max_chunk_chars:
                chunks.append(para)
            else:
                for start in range(0, len(para), self.max_chunk_chars):
                    piece = para[start : start + self.max_chunk_chars].strip()
                    if piece:
                        chunks.append(piece)
        return chunks

    def sync(self) -> dict[str, int]:
        """Incrementally sync knowledge_dir into collection. Returns {added, updated, deleted, unchanged}."""
        stats = {"added": 0, "updated": 0, "deleted": 0, "unchanged": 0}
        if self.collection is None:
            return stats

        self.kb_dir.mkdir(parents=True, exist_ok=True)
        disk_files: dict[str, str] = {}
        for path in sorted(self.kb_dir.iterdir()):
            if path.is_file() and path.suffix.lower() in (".txt", ".md"):
                content = path.read_text(encoding="utf-8", errors="replace")
                disk_files[path.name] = content

        existing = self.collection.get() or {}
        existing_ids = existing.get("ids") or []
        existing_metas = existing.get("metadatas") or []

        by_source: dict[str, list[tuple[str, str]]] = {}
        for idx, doc_id in enumerate(existing_ids):
            meta = existing_metas[idx] if idx < len(existing_metas) and existing_metas[idx] else {}
            src = str(meta.get("source") or "")
            fhash = str(meta.get("file_hash") or "")
            if src:
                by_source.setdefault(src, []).append((doc_id, fhash))

        # Delete removed files
        to_delete: list[str] = []
        for src, entries in by_source.items():
            if src not in disk_files:
                to_delete.extend(doc_id for doc_id, _ in entries)
                stats["deleted"] += 1

        # Upsert new or changed files
        for filename, content in disk_files.items():
            fhash = self._file_hash(content)
            prev_entries = by_source.get(filename, [])
            if prev_entries and all(h == fhash for _, h in prev_entries):
                stats["unchanged"] += 1
                continue

            if prev_entries:
                to_delete.extend(doc_id for doc_id, _ in prev_entries)
                stats["updated"] += 1
            else:
                stats["added"] += 1

            chunks = self._chunk_text(content)
            if chunks:
                ids = [f"{filename}:{idx}:{fhash}" for idx in range(len(chunks))]
                metadatas = [
                    {"source": filename, "file_hash": fhash, "chunk_idx": idx}
                    for idx in range(len(chunks))
                ]
                self.collection.upsert(documents=chunks, metadatas=metadatas, ids=ids)

        if to_delete:
            self.collection.delete(ids=to_delete)

        logger.info("KnowledgeIndexer sync complete: %s", stats)
        return stats

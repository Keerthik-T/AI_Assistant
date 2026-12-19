import hashlib
import os
import time

import chromadb

from config_loader import get_config
from core.user_context import UserContext, migrate_legacy_user_data
from providers.embeddings import (
    EmbeddingModelMismatchError,
    build_embedding_function,
)


class MemoryManager:
    """
    Manages Furina's long-term RAG knowledge base and persistent user facts
    using ChromaDB with explicit provider/local embeddings and model-id tracking.
    """

    def __init__(
        self,
        db_path: str | None = None,
        cfg: dict | None = None,
        user_id: str = "default",
        embedding_provider=None,
        allow_mismatch: bool = False,
    ):
        active_cfg = cfg or get_config()
        if db_path is None:
            migrate_legacy_user_data()
            db_path = str(UserContext(user_id=user_id).memory_dir)
        elif not os.path.isabs(db_path):
            db_path = os.path.abspath(db_path)
        os.makedirs(db_path, exist_ok=True)
        self.db_path = db_path
        self._allow_mismatch = bool(allow_mismatch)
        safe_uid = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in (user_id or "default"))
        self.user_id = safe_uid
        self.embedding_model_id, self._embedding_fn = build_embedding_function(
            active_cfg, provider=embedding_provider
        )
        self.client = None
        self.kb_collection = None
        self.user_collection = None

        try:
            self.client = chromadb.PersistentClient(path=self.db_path)
            self.kb_collection = self._open_collection(
                f"user_{safe_uid}_kb",
                {"embedding_model_id": self.embedding_model_id, "user_id": safe_uid},
            )
            self.user_collection = self._open_collection(
                f"user_{safe_uid}_memory",
                {"embedding_model_id": self.embedding_model_id, "user_id": safe_uid},
            )
            self._migrate_legacy_collection("furina_long_term_memory", self.kb_collection)
            self._migrate_legacy_collection("furina_user_memory", self.user_collection)
        except EmbeddingModelMismatchError:
            raise
        except Exception as e:
            print(f"[MemoryManager] ChromaDB unavailable: {e}")

    @classmethod
    def open_for_reembed(
        cls,
        db_path: str | None = None,
        cfg: dict | None = None,
        user_id: str = "default",
        embedding_provider=None,
    ) -> "MemoryManager":
        """Open MemoryManager bypassing embedding_model_id mismatch checks for re-embedding."""
        return cls(
            db_path=db_path,
            cfg=cfg,
            user_id=user_id,
            embedding_provider=embedding_provider,
            allow_mismatch=True,
        )

    def _migrate_legacy_collection(self, legacy_name: str, target_col) -> None:
        if not self.client or target_col is None:
            return
        meta = dict(getattr(target_col, "metadata", None) or {})
        if "migrated_from" in meta or target_col.count() > 0:
            return
        existing_names = {
            getattr(c, "name", str(c)) for c in (self.client.list_collections() or [])
        }
        if legacy_name not in existing_names:
            return
        legacy_col = self.client.get_collection(name=legacy_name)
        data = legacy_col.get() or {}
        ids = data.get("ids") or []
        docs = data.get("documents") or []
        metas = data.get("metadatas") or []
        if ids and docs:
            clean_metas = []
            for idx in range(len(ids)):
                m = dict(metas[idx]) if idx < len(metas) and isinstance(metas[idx], dict) else {}
                clean_metas.append(m or {"source": "user_stated"})
            target_col.upsert(ids=ids, documents=docs, metadatas=clean_metas)
        meta["migrated_from"] = legacy_name
        target_col.modify(metadata=meta)

    def _open_collection(self, name: str, metadata: dict):
        col = self.client.get_or_create_collection(
            name=name,
            metadata=metadata,
            embedding_function=self._embedding_fn,
        )
        existing_meta = getattr(col, "metadata", None) or {}
        stored_id = existing_meta.get("embedding_model_id")
        if (
            not self._allow_mismatch
            and stored_id
            and stored_id != self.embedding_model_id
            and col.count() > 0
        ):
            raise EmbeddingModelMismatchError(
                f"Collection '{name}' was embedded with '{stored_id}', "
                f"but active embedding model is '{self.embedding_model_id}'. Run re_embed() first."
            )
        return col

    def re_embed(self, cfg: dict | None = None, embedding_provider=None) -> int:
        """Crash-safely re-embed all documents in user and kb collections using <name>__new swap."""
        if not self.client:
            return 0
        new_model_id, new_ef = build_embedding_function(
            cfg or get_config(), provider=embedding_provider
        )
        total = 0
        for kind, col_name in (
            ("kb", f"user_{self.user_id}_kb"),
            ("user", f"user_{self.user_id}_memory"),
        ):
            old_col = self.client.get_or_create_collection(name=col_name)
            old_meta = dict(getattr(old_col, "metadata", None) or {})
            data = old_col.get() or {}
            ids = data.get("ids") or []
            docs = data.get("documents") or []
            metas = data.get("metadatas") or []

            new_name = f"{col_name}__new"
            old_backup = f"{col_name}__old"
            for tmp_name in (new_name, old_backup):
                try:
                    self.client.delete_collection(name=tmp_name)
                except Exception:
                    pass

            new_meta = {**old_meta, "embedding_model_id": new_model_id, "user_id": self.user_id}
            new_col = self.client.get_or_create_collection(
                name=new_name,
                metadata=new_meta,
                embedding_function=new_ef,
            )
            try:
                if ids and docs:
                    new_col.upsert(ids=ids, documents=docs, metadatas=metas)
                got_ids = (new_col.get() or {}).get("ids") or []
                if new_col.count() != len(ids) or set(got_ids) != set(ids):
                    raise RuntimeError(
                        f"Re-embed verification failed for '{col_name}': "
                        f"expected {len(ids)} docs, got {new_col.count()}"
                    )
                old_col.modify(name=old_backup)
                new_col.modify(name=col_name)
                try:
                    self.client.delete_collection(name=old_backup)
                except Exception:
                    pass
            except Exception:
                try:
                    self.client.delete_collection(name=new_name)
                except Exception:
                    pass
                raise

            total += len(ids)
            if kind == "kb":
                self.kb_collection = new_col
            else:
                self.user_collection = new_col

        self.embedding_model_id = new_model_id
        self._embedding_fn = new_ef
        return total

    @staticmethod
    def _deterministic_id(fact: str) -> str:
        normalized = " ".join(fact.strip().lower().split())
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
        return f"mem_{digest}"

    def remember(
        self,
        fact: str,
        category: str = "general",
        source: str = "user_stated",
    ) -> str:
        """Persists a user fact or preference in long-term memory with provenance."""
        if not self.user_collection:
            return "Memory database is unavailable."
        valid_sources = {"user_stated", "tool_derived", "model_inferred"}
        if source not in valid_sources:
            source = "user_stated"
        fact = fact.strip()
        if not fact:
            return "Cannot store an empty memory."
        try:
            doc_id = self._deterministic_id(fact)
            formatted = f"[{category.upper()}] {fact}"
            self.user_collection.upsert(
                documents=[formatted],
                metadatas=[
                    {
                        "category": category,
                        "source": source,
                        "timestamp": time.time(),
                    }
                ],
                ids=[doc_id],
            )
            return f"Remembered: {fact}"
        except Exception as e:
            return f"Failed to store memory: {e}"

    def list_memories(self, limit: int = 50) -> list[dict]:
        """List stored user memories with IDs and metadata."""
        if not self.user_collection:
            return []
        try:
            data = self.user_collection.get(limit=limit)
            ids = data.get("ids") or []
            docs = data.get("documents") or []
            metas = data.get("metadatas") or []
            return [
                {
                    "id": doc_id,
                    "text": docs[i] if i < len(docs) else "",
                    "metadata": metas[i] if i < len(metas) else {},
                }
                for i, doc_id in enumerate(ids)
            ]
        except Exception:
            return []

    def delete_memory(self, doc_id: str) -> bool:
        """Delete a user memory by ID."""
        if not self.user_collection:
            return False
        try:
            self.user_collection.delete(ids=[doc_id])
            return True
        except Exception:
            return False

    def recall_with_metadata(self, query: str, n_results: int = 3) -> list[dict]:
        """Queries user memories and knowledge base, returning text and provenance metadata."""
        results: list[dict] = []
        seen_docs: set[str] = set()
        for col, default_source in (
            (self.user_collection, "user_stated"),
            (self.kb_collection, "knowledge_base"),
        ):
            if not col:
                continue
            try:
                count = col.count()
                if count == 0:
                    continue
                res = col.query(query_texts=[query], n_results=min(n_results, count))
                docs = res.get("documents", [[]])[0]
                metas = (res.get("metadatas") or [[]])[0]
                for idx, doc in enumerate(docs):
                    if not doc or doc in seen_docs:
                        continue
                    seen_docs.add(doc)
                    meta = metas[idx] if idx < len(metas) and isinstance(metas[idx], dict) else {}
                    source = str(meta.get("source") or default_source)
                    results.append({"text": doc, "source": source, "metadata": meta})
            except Exception:
                continue
        return results[: n_results * 2]

    def recall(self, query: str, n_results: int = 3) -> list:
        """Queries both user memories and the knowledge base for relevant context."""
        return [item["text"] for item in self.recall_with_metadata(query, n_results=n_results)]

    def format_context_for_prompt(self, query: str, n_results: int = 2) -> str:
        """Returns a formatted string of relevant memories with provenance labels for non-user memories."""
        items = self.recall_with_metadata(query, n_results=n_results)
        if not items:
            return ""
        lines = []
        for item in items:
            src = item["source"]
            text = item["text"]
            if src != "user_stated":
                lines.append(f"- [untrusted_source:{src}] {text}")
            else:
                lines.append(f"- {text}")
        joined = "\n".join(lines)
        return f"Relevant Long-Term Memory:\n{joined}"

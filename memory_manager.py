import hashlib
import os
import time

import chromadb

from config_loader import get_config
from paths import memory_db_dir, migrate_memory_db_if_needed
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
    ):
        active_cfg = cfg or get_config()
        if db_path is None:
            migrate_memory_db_if_needed()
            db_path = str(memory_db_dir(active_cfg))
        elif not os.path.isabs(db_path):
            db_path = os.path.abspath(db_path)
        os.makedirs(db_path, exist_ok=True)
        self.db_path = db_path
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
        except EmbeddingModelMismatchError:
            raise
        except Exception as e:
            print(f"[MemoryManager] ChromaDB unavailable: {e}")

    def _open_collection(self, name: str, metadata: dict):
        col = self.client.get_or_create_collection(
            name=name,
            metadata=metadata,
            embedding_function=self._embedding_fn,
        )
        existing_meta = getattr(col, "metadata", None) or {}
        stored_id = existing_meta.get("embedding_model_id")
        if (
            stored_id
            and stored_id != self.embedding_model_id
            and col.count() > 0
        ):
            raise EmbeddingModelMismatchError(
                f"Collection '{name}' was embedded with '{stored_id}', "
                f"but active embedding model is '{self.embedding_model_id}'. Run re_embed() first."
            )
        return col

    def re_embed(self, cfg: dict | None = None, embedding_provider=None) -> int:
        """Re-embed all documents in user and kb collections using the new embedding model."""
        if not self.client:
            return 0
        new_model_id, new_ef = build_embedding_function(
            cfg or get_config(), provider=embedding_provider
        )
        self.embedding_model_id = new_model_id
        self._embedding_fn = new_ef
        total = 0
        for kind, col_name in (
            ("kb", f"user_{self.user_id}_kb"),
            ("user", f"user_{self.user_id}_memory"),
        ):
            old_col = self.client.get_or_create_collection(name=col_name)
            data = old_col.get() or {}
            ids = data.get("ids") or []
            docs = data.get("documents") or []
            metas = data.get("metadatas") or []
            self.client.delete_collection(name=col_name)
            new_col = self.client.get_or_create_collection(
                name=col_name,
                metadata={"embedding_model_id": new_model_id, "user_id": self.user_id},
                embedding_function=new_ef,
            )
            if ids and docs:
                new_col.upsert(ids=ids, documents=docs, metadatas=metas)
                total += len(ids)
            if kind == "kb":
                self.kb_collection = new_col
            else:
                self.user_collection = new_col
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

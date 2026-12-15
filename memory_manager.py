import hashlib
import os
import time

import chromadb

from config_loader import get_config
from paths import memory_db_dir, migrate_memory_db_if_needed


class MemoryManager:
    """
    Manages Furina's long-term RAG knowledge base and persistent user facts
    using ChromaDB.
    """

    def __init__(self, db_path: str | None = None, cfg: dict | None = None):
        if db_path is None:
            active_cfg = cfg or get_config()
            migrate_memory_db_if_needed()
            db_path = str(memory_db_dir(active_cfg))
        elif not os.path.isabs(db_path):
            db_path = os.path.abspath(db_path)
        os.makedirs(db_path, exist_ok=True)
        self.db_path = db_path
        self.client = None
        self.kb_collection = None
        self.user_collection = None

        try:
            self.client = chromadb.PersistentClient(path=self.db_path)
            self.kb_collection = self.client.get_or_create_collection(
                name="furina_long_term_memory",
                metadata={"embedding_function": "default"},
            )
            self.user_collection = self.client.get_or_create_collection(
                name="furina_user_memory",
                metadata={"embedding_function": "default"},
            )
        except Exception as e:
            print(f"[MemoryManager] ChromaDB unavailable: {e}")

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

    def recall(self, query: str, n_results: int = 3) -> list:
        """Queries both user memories and the knowledge base for relevant context."""
        results = []
        for col in (self.user_collection, self.kb_collection):
            if not col:
                continue
            try:
                count = col.count()
                if count == 0:
                    continue
                res = col.query(query_texts=[query], n_results=min(n_results, count))
                docs = res.get("documents", [[]])[0]
                for doc in docs:
                    if doc and doc not in results:
                        results.append(doc)
            except Exception:
                continue
        return results[: n_results * 2]

    def format_context_for_prompt(self, query: str, n_results: int = 2) -> str:
        """Returns a formatted string of relevant memories to inject into the prompt."""
        docs = self.recall(query, n_results=n_results)
        if not docs:
            return ""
        joined = "\n".join(f"- {d}" for d in docs)
        return f"Relevant Long-Term Memory:\n{joined}"

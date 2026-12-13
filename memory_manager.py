import os
import time
import uuid


class MemoryManager:
    """
    Manages Furina's long-term RAG knowledge base and persistent user facts
    using ChromaDB with optional lazy loading for 8 GB RAM systems.
    """

    def __init__(
        self,
        db_path: str = "memory_db",
        enabled: bool = True,
        lazy_load: bool = True,
    ):
        if not os.path.isabs(db_path):
            db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), db_path)
        os.makedirs(db_path, exist_ok=True)
        self.db_path = db_path
        self.enabled = enabled
        self.lazy_load = lazy_load
        self.client = None
        self.kb_collection = None
        self.user_collection = None

        if self.enabled and not self.lazy_load:
            self._ensure_initialized()

    def _ensure_initialized(self) -> bool:
        if not self.enabled:
            return False
        if self.client is not None:
            return True
        try:
            import chromadb

            self.client = chromadb.PersistentClient(path=self.db_path)
            self.kb_collection = self.client.get_or_create_collection(
                name="furina_long_term_memory"
            )
            self.user_collection = self.client.get_or_create_collection(
                name="furina_user_memory"
            )
            return True
        except Exception as e:
            print(f"[MemoryManager] ChromaDB unavailable: {e}")
            return False

    def remember(self, fact: str, category: str = "general") -> str:
        """Persists a user fact or preference in long-term memory."""
        if not self._ensure_initialized() or not self.user_collection:
            return "Memory database is unavailable or disabled."
        fact = fact.strip()
        if not fact:
            return "Cannot store an empty memory."
        try:
            doc_id = f"mem_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            formatted = f"[{category.upper()}] {fact}"
            self.user_collection.upsert(
                documents=[formatted],
                metadatas=[{"category": category, "timestamp": time.time()}],
                ids=[doc_id],
            )
            return f"Remembered: {fact}"
        except Exception as e:
            return f"Failed to store memory: {e}"

    def recall(self, query: str, n_results: int = 3) -> list:
        """Queries both user memories and the knowledge base for relevant context."""
        if not self._ensure_initialized():
            return []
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

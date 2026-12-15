"""Thin CLI wrapper over KnowledgeIndexer."""

from config_loader import get_config
from knowledge_indexer import KnowledgeIndexer
from memory_manager import MemoryManager
from paths import knowledge_dir


def build_knowledge_base(cfg: dict | None = None) -> dict[str, int]:
    print("Initializing FurinaOS Knowledge Base Builder...")
    active_cfg = cfg or get_config()
    mm = MemoryManager(cfg=active_cfg)
    indexer = KnowledgeIndexer(
        collection=mm.kb_collection,
        kb_dir=knowledge_dir(active_cfg),
    )
    stats = indexer.sync()
    print(f"Knowledge base sync complete: {stats}")
    return stats


if __name__ == "__main__":
    build_knowledge_base()

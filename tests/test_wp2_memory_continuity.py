import copy
import json
from pathlib import Path

import chromadb
import pytest

from config_loader import DEFAULT_CONFIG
from core.user_context import UserContext
from memory_manager import MemoryManager
from providers.embeddings import (
    EmbeddingModelMismatchError,
    LocalHashEmbeddingFunction,
    build_embedding_function,
)


def _cfg(provider: str = "local_hash", model: str = "local-hash-384") -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["embeddings"] = {"provider": provider, "model": model}
    return cfg


def test_wp2_legacy_chroma_collections_migrated_idempotently(tmp_path):
    db_dir = tmp_path / "memory"
    db_dir.mkdir(parents=True)
    ef = LocalHashEmbeddingFunction()
    client = chromadb.PersistentClient(path=str(db_dir))
    legacy_user = client.get_or_create_collection("furina_user_memory", embedding_function=ef)
    legacy_user.add(
        ids=["leg1"],
        documents=["[GENERAL] User likes Earl Grey tea"],
        metadatas=[{"source": "user_stated", "category": "general", "timestamp": 1234.5}],
    )
    legacy_kb = client.get_or_create_collection("furina_long_term_memory", embedding_function=ef)
    legacy_kb.add(
        ids=["kb1"],
        documents=["FurinaOS architecture doc"],
        metadatas=[{"source": "knowledge_base", "category": "docs", "timestamp": 1000.0}],
    )

    mm = MemoryManager(db_path=str(db_dir), cfg=_cfg(), user_id="default")
    mems = mm.list_memories()
    assert len(mems) == 1
    assert "Earl Grey tea" in mems[0]["text"]
    assert mems[0]["metadata"]["source"] == "user_stated"
    assert mems[0]["metadata"]["category"] == "general"
    assert mems[0]["metadata"]["timestamp"] == 1234.5
    assert (mm.user_collection.metadata or {}).get("migrated_from") == "furina_user_memory"
    assert mm.kb_collection.count() == 1
    assert (mm.kb_collection.metadata or {}).get("migrated_from") == "furina_long_term_memory"

    # Legacy collections must never be deleted
    names = [c.name for c in client.list_collections()]
    assert "furina_user_memory" in names
    assert "furina_long_term_memory" in names

    # Idempotent on second open (even if user deletes the migrated memory)
    assert mm.delete_memory("leg1") is True
    mm2 = MemoryManager(db_path=str(db_dir), cfg=_cfg(), user_id="default")
    assert mm2.list_memories() == []


def test_wp2_open_for_reembed_and_crash_safe_reembed_and_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    ctx = UserContext("alice", base_dir=tmp_path)
    ctx.ensure_dirs()

    mm = MemoryManager(db_path=str(ctx.memory_dir), cfg=_cfg("local_hash", "hash-v1"), user_id="alice")
    mm.remember("Alice likes matcha", category="preference", source="user_stated")

    # Opening with mismatched model normally raises
    with pytest.raises(EmbeddingModelMismatchError):
        MemoryManager(db_path=str(ctx.memory_dir), cfg=_cfg("local_hash", "hash-v2"), user_id="alice")

    # open_for_reembed skips mismatch check
    mm_re = MemoryManager.open_for_reembed(
        db_path=str(ctx.memory_dir), cfg=_cfg("local_hash", "hash-v2"), user_id="alice"
    )

    # Forced exception mid-reembed leaves original collection intact
    original_upsert = None

    class _BoomProvider:
        def embed(self, texts, model=""):
            raise RuntimeError("boom mid re-embed")

    with pytest.raises(RuntimeError, match="boom"):
        mm_re.re_embed(cfg=_cfg("custom", "bad-model"), embedding_provider=_BoomProvider())

    # Original data must still be readable under hash-v1
    mm_check = MemoryManager(db_path=str(ctx.memory_dir), cfg=_cfg("local_hash", "hash-v1"), user_id="alice")
    assert len(mm_check.list_memories()) == 1
    assert "matcha" in mm_check.list_memories()[0]["text"]

    # Real re-embed succeeds and CLI `furinaos re-embed --user alice` works
    from furinaos import main as cli_main

    monkeypatch.setattr(
        "config_loader.get_config",
        lambda *a, **kw: _cfg("local_hash", "hash-v2"),
    )
    rc = cli_main(["re-embed", "--user", "alice"])
    assert rc == 0

    mm_v2 = MemoryManager(db_path=str(ctx.memory_dir), cfg=_cfg("local_hash", "hash-v2"), user_id="alice")
    assert len(mm_v2.list_memories()) == 1
    assert "matcha" in mm_v2.list_memories()[0]["text"]


def test_wp2_auto_embedding_provider_online_and_offline_fallback():
    class _FakeEmbProvider:
        def __init__(self, available: bool, supports_emb: bool):
            self._avail = available
            self._emb = supports_emb

        def is_available(self) -> bool:
            return self._avail

        def supports_embeddings(self) -> bool:
            return self._emb

        def embed(self, texts, model=""):
            return [[0.1, 0.2, 0.3] for _ in texts]

    cfg_auto = _cfg("auto", "nomic-embed-text")
    mid, fn = build_embedding_function(cfg_auto, provider=_FakeEmbProvider(True, True))
    assert "nomic-embed-text" in mid
    assert fn(["hello"]) == [[0.1, 0.2, 0.3]]

    # Offline / unavailable falls back gracefully to local_hash
    mid_off, fn_off = build_embedding_function(cfg_auto, provider=_FakeEmbProvider(False, True))
    assert mid_off == "local-hash-384"
    assert isinstance(fn_off, LocalHashEmbeddingFunction)


def test_wp2_recall_at_3_baseline(tmp_path):
    eval_path = Path("tests/eval/recall_set.json")
    pairs = json.loads(eval_path.read_text(encoding="utf-8"))
    assert len(pairs) >= 30

    mm = MemoryManager(db_path=str(tmp_path / "eval_db"), cfg=_cfg(), user_id="eval")
    docs = [p["document"] for p in pairs]
    ids = [f"eval_{i}" for i in range(len(docs))]
    mm.user_collection.upsert(ids=ids, documents=docs, metadatas=[{"source": "user_stated"} for _ in docs])

    hits = 0
    for p in pairs:
        recalled = mm.recall(p["query"], n_results=3)
        if p["document"] in recalled[:3]:
            hits += 1
    recall_at_3 = hits / len(pairs)
    print(f"Measured local_hash recall@3 = {recall_at_3:.3f} ({hits}/{len(pairs)})")
    assert recall_at_3 >= 0.70

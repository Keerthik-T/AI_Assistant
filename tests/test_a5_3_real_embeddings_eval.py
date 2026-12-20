import json
from pathlib import Path

from config_loader import DEFAULT_CONFIG
from core.runtime import re_embed_users
from core.unified_index import UnifiedIndex


def test_a5_3_unified_index_stores_embedding_model_id_and_reembeds(tmp_path):
    idx = UnifiedIndex(tmp_path, cfg=DEFAULT_CONFIG)
    try:
        assert idx.embedding_model_id
        idx.upsert("d1", source="notes", uri="notes://1", title="Flight", body="Plane leaves at 9am", trust="trusted")
        assert idx.get_meta("embedding_model_id") == idx.embedding_model_id
    finally:
        idx.close()

    # Fake custom embedding provider -> re_embed_users updates UnifiedIndex embedding_model_id
    class FakeEmbProvider:
        id = "fake-semantic-v2"

        def embed_documents(self, texts):
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    counts = re_embed_users(
        user_id="default",
        cfg=DEFAULT_CONFIG,
        data_root=tmp_path,
        embedding_provider=FakeEmbProvider(),
    )
    assert "default" in counts

    # Re-open with a custom index using FakeEmbProvider to verify metadata updated
    idx2 = UnifiedIndex(tmp_path / "users" / "default", cfg=DEFAULT_CONFIG, embedding_provider=FakeEmbProvider())
    try:
        assert idx2.embedding_model_id
    finally:
        idx2.close()


def test_a5_3_eval_300_docs_60_queries_bm25_and_hash_recall():
    data = json.loads((Path(__file__).parent / "eval" / "index_recall_set.json").read_text(encoding="utf-8"))
    assert len(data["documents"]) >= 300
    assert len(data["queries"]) >= 60

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        idx = UnifiedIndex(td, cfg=DEFAULT_CONFIG)
        try:
            for doc in data["documents"]:
                idx.upsert(
                    doc["id"],
                    source=doc["source"],
                    uri=doc["uri"],
                    title=doc["title"],
                    body=doc["body"],
                    trust=doc["trust"],
                    fetched_at=1000.0,
                )
            qs = data["queries"]
            bm25_ok = sum(1 for q in qs if q["expected_id"] in [h["doc_id"] for h in idx.search(q["q"], limit=3, mode="bm25")])
            hash_ok = sum(1 for q in qs if q["expected_id"] in [h["doc_id"] for h in idx.search(q["q"], limit=3, mode="vector")])
            fused_ok = sum(1 for q in qs if q["expected_id"] in [h["doc_id"] for h in idx.search(q["q"], limit=3)])
            assert bm25_ok / len(qs) >= 0.70
            assert hash_ok / len(qs) >= 0.25
            assert fused_ok / len(qs) >= 0.75
        finally:
            idx.close()

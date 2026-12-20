import json
from pathlib import Path
import time

from core.unified_index import UnifiedIndex


def test_wp_a3_natural_language_questions_and_recall_at_3(tmp_path):
    eval_path = Path(__file__).parent / "eval" / "index_recall_set.json"
    data = json.loads(eval_path.read_text(encoding="utf-8"))
    assert len(data["queries"]) >= 30

    idx = UnifiedIndex(tmp_path)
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

        # Required 3 natural-language queries must return the right document in top 1..3
        for must_q, exp in [
            ("when is the Acme invoice due", "doc_acme_inv"),
            ("when do I need to pay Acme", "doc_acme_inv"),
            ("how often rotate the zephyr key", "doc_zephyr_key"),
        ]:
            hits = idx.search(must_q, limit=3)
            assert hits, f"No hits for {must_q!r}"
            assert exp in [h["doc_id"] for h in hits], f"Expected {exp} in {[h['doc_id'] for h in hits]} for {must_q!r}"

        # Overall recall@3 across all 30 queries >= 0.90
        hits_ok = 0
        for qitem in data["queries"]:
            res = idx.search(qitem["q"], limit=3)
            if qitem["expected_id"] in [h["doc_id"] for h in res]:
                hits_ok += 1
        recall3 = hits_ok / len(data["queries"])
        assert recall3 >= 0.90, f"recall@3 too low: {recall3:.3f}"
    finally:
        idx.close()


def test_wp_a3_since_filter_enabled_sources_and_extended_secret_denylist(tmp_path):
    secret_dir = tmp_path / "files"
    secret_dir.mkdir()
    for name in ("credentials.txt", "secrets.md", "tokens.json", "vault.kdbx", ".npmrc", ".pypirc", ".netrc", "id_rsa.pem", "priv.key", "cert.p12"):
        (secret_dir / name).write_text("TOP_SECRET_VALUE_999", encoding="utf-8")
    (secret_dir / ".ssh").mkdir()
    (secret_dir / ".ssh" / "config").write_text("TOP_SECRET_SSH", encoding="utf-8")
    (secret_dir / ".aws").mkdir()
    (secret_dir / ".aws" / "credentials").write_text("TOP_SECRET_AWS", encoding="utf-8")
    (secret_dir / "safe_note.md").write_text("Public project notes here.", encoding="utf-8")

    idx = UnifiedIndex(tmp_path)
    try:
        idx.sync_paths([secret_dir], source="notes", trust="trusted")
        assert idx.search("TOP_SECRET_VALUE_999") == []
        assert idx.search("TOP_SECRET_SSH") == []
        assert idx.search("TOP_SECRET_AWS") == []
        assert len(idx.search("Public project notes")) == 1

        # since + enabled_sources filters
        idx.upsert("old_doc", source="mail", uri="mail://1", title="Old", body="alpha beta", fetched_at=100.0, trust="untrusted")
        idx.upsert("new_doc", source="mail", uri="mail://2", title="New", body="alpha beta", fetched_at=500.0, trust="untrusted")
        assert [h["doc_id"] for h in idx.search("alpha", since=300.0)] == ["new_doc"]
        assert idx.search("alpha", enabled_sources={"notes"}) == []
    finally:
        idx.close()

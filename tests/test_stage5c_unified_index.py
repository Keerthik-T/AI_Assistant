import copy
import json

import requests

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def test_stage5c_unified_index_fts5_provenance_denylist_and_job_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    ollama_srv, ollama_host, _ = start_fake_ollama_server()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = ollama_host
    cfg["llm"]["model"] = "gemma4:e2b"

    # Create a secret file and a normal note file
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    (notes_dir / "architecture.md").write_text("FurinaOS uses SQLite FTS5 for unified search.", encoding="utf-8")
    (notes_dir / ".env").write_text("SECRET_API_KEY=supersecret_fts_value", encoding="utf-8")

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        tok = daemon.create_user_token("alice")
        sess = runtime.get_session("alice")

        # Seed cached page into WebPageCache and run index_sync job through real daemon
        sess.tools._get_web_cache().put(
            "https://example.com/fts",
            "FTS5 Article",
            "Unified local index supports provenance and trust labels.",
            "text/html",
        )

        # Trigger index_sync job
        r_job = requests.post(
            f"{daemon.base_url}/jobs",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "kind": "index_sync",
                "params": {"paths": [str(notes_dir)]},
                "grants": ["risk:safe", f"fs.read:{notes_dir}"],
            },
            timeout=5.0,
        )
        assert r_job.status_code == 200
        job_id = r_job.json()["id"]

        # Wait for job completion
        import time

        deadline = time.monotonic() + 10.0
        job_state = None
        while time.monotonic() < deadline:
            rj = requests.get(
                f"{daemon.base_url}/jobs/{job_id}",
                headers={"Authorization": f"Bearer {tok}"},
                timeout=5.0,
            ).json()
            if rj["state"] in ("succeeded", "failed"):
                job_state = rj["state"]
                break
            time.sleep(0.1)
        assert job_state == "succeeded"

        # Query via real daemon /chat using search_everything
        replies = iter(
            [
                json.dumps({"tool": "search_everything", "args": {"query": "provenance"}}),
                '{"answer": "Found provenance in unified index."}',
            ]
        )
        sess.llm.chat = lambda msgs, tools=None, options=None: type(
            "R", (), {"text": next(replies), "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}}
        )()

        r_chat = requests.post(
            f"{daemon.base_url}/chat",
            headers={"Authorization": f"Bearer {tok}"},
            json={"message": "Search everything for provenance"},
            timeout=10.0,
        )
        assert r_chat.status_code == 200

        # Direct dispatch checks: provenance + trust label + secret denylist
        _, note_hit = sess.tool_registry.dispatch("search_everything", {"query": "SQLite FTS5"}, origin="user")
        assert "notes" in note_hit or "files" in note_hit
        assert "trusted" in note_hit.lower()

        _, web_hit = sess.tool_registry.dispatch("search_everything", {"query": "provenance"}, origin="user")
        assert "web_cache" in web_hit
        assert "untrusted" in web_hit.lower()

        _, secret_hit = sess.tool_registry.dispatch("search_everything", {"query": "supersecret_fts_value"}, origin="user")
        assert secret_hit.startswith("No matches found")
    finally:
        daemon.stop()
        ollama_srv.shutdown()
        ollama_srv.server_close()

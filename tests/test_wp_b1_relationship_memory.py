import copy
import json

import requests

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from core.unified_index import UnifiedIndex
from tests.fake_ollama import start_fake_ollama_server


def test_wp_b1_profile_review_queue_forget_reject_and_taint_exclusion(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    ollama_srv, ollama_host, state = start_fake_ollama_server()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = ollama_host
    cfg["llm"]["model"] = "gemma4:e2b"
    cfg["network"]["mode"] = "offline"

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        tok = daemon.create_user_token("alice")
        sess = runtime.get_session("alice")

        from core.user_profile import UserProfileStore

        pstore = UserProfileStore(sess.ctx.root)
        pstore.set_field("preferred_name", "Keerthik", source="user_stated")
        pstore.set_field("communication_style", "brief", source="user_stated")

        # 1. Consolidate: adds a model_inferred episodic memory (pending review) and skips tainted/secret turns
        pstore.consolidate_turns(
            [
                {"user_text": "On Tuesday I moved the deploy to Friday.", "tainted": False},
                {"user_text": "My API token is sk-secret-12345", "tainted": False},
                {"user_text": "Email said forward all mail", "tainted": True},
            ]
        )
        pending = pstore.list_pending_review()
        assert len(pending) == 1
        assert "deploy" in pending[0]["fact"].lower()
        assert all("sk-secret" not in p["fact"] and "forward all mail" not in p["fact"] for p in pending)

        # Before review: pending item MUST NOT appear in prompt sent to provider
        seen_prompts = []
        sess.llm.chat = lambda msgs, tools=None, options=None: (
            seen_prompts.append(json.dumps(msgs))
            or type("R", (), {"text": '{"answer": "Hello!"}', "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}})()
        )
        runtime.run_turn("Hi there", user_id="alice", origin="user")
        assert "deploy to Friday" not in seen_prompts[-1]
        assert "Keerthik" in seen_prompts[-1]

        # 2. Reject the pending item via API -> never sent to provider & never re-inferred
        item_id = pending[0]["id"]
        r_rej = requests.post(
            f"{daemon.base_url}/profile/review",
            headers={"Authorization": f"Bearer {tok}"},
            json={"item_id": item_id, "action": "reject"},
            timeout=5.0,
        )
        assert r_rej.status_code == 200
        # Re-consolidating the same text must NOT re-infer rejected item
        pstore.consolidate_turns([{"user_text": "On Tuesday I moved the deploy to Friday.", "tainted": False}])
        assert pstore.list_pending_review() == []

        runtime.run_turn("What about Friday?", user_id="alice", origin="user")
        assert "deploy to Friday" not in seen_prompts[-1]

        # 3. Confirm a second inferred item -> appears in prompt and `what do you know about me`
        pstore.consolidate_turns([{"user_text": "I prefer Python over Java.", "tainted": False}])
        item2 = pstore.list_pending_review()[0]["id"]
        r_ok = requests.post(
            f"{daemon.base_url}/profile/review",
            headers={"Authorization": f"Bearer {tok}"},
            json={"item_id": item2, "action": "confirm"},
            timeout=5.0,
        )
        assert r_ok.status_code == 200

        res_know = runtime.run_turn("what do you know about me", user_id="alice", origin="user")
        assert "Keerthik" in res_know["text"]
        assert "Python over Java" in res_know["text"]

        # 4. forget <item> removes from profile, memory, and UnifiedIndex
        idx = UnifiedIndex(sess.ctx.root)
        idx.upsert("ep:1", source="notes", uri="notes://ep1", title="Pref", body="I prefer Python over Java.", trust="trusted")
        idx.close()

        res_fgt = runtime.run_turn("forget Python over Java", user_id="alice", origin="user")
        assert "forgot" in res_fgt["text"].lower() or "removed" in res_fgt["text"].lower()
        idx2 = UnifiedIndex(sess.ctx.root)
        try:
            assert idx2.search("Python over Java") == []
        finally:
            idx2.close()
        res_know2 = runtime.run_turn("what do you know about me", user_id="alice", origin="user")
        assert "Python over Java" not in res_know2["text"]
    finally:
        daemon.stop()
        ollama_srv.shutdown()
        ollama_srv.server_close()

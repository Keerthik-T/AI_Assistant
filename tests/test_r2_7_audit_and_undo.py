import copy
import json

import requests

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def test_r2_7_audit_jsonl_records_allow_ask_deny_and_undo_restores_file(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"

    target_file = tmp_path / "notes.txt"
    target_file.write_text("original content", encoding="utf-8")

    # Approve write_file ASK, deny execute ASK
    def confirm(title, msg):
        return "Write" in title

    runtime = CoreRuntime(cfg=cfg, confirm_callback=confirm, data_root=tmp_path)
    daemon = DaemonServer(runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        sess = runtime.get_session("alice")

        # 1. ALLOW (get_system_metrics)
        # 2. ASK-approved (write_file -> overwrites notes.txt after undo snapshot)
        # 3. Reads external (web_search) -> taints turn
        # 4. DENY (open_url on tainted turn)
        replies = iter(
            [
                '{"tool": "get_system_metrics", "args": {}}',
                json.dumps({"tool": "write_file", "args": {"filepath": str(target_file), "content": "overwritten"}}),
                '{"tool": "web_search", "args": {"query": "test"}}',
                '{"tool": "open_url", "args": {"url": "https://example.com"}}',
                '{"answer": "All done."}',
            ]
        )
        sess.tools.web_search = lambda query: "Search snippet"
        orig_chat = sess.llm.chat
        sess.llm.chat = lambda msgs, tools=None, options=None: type(
            "R", (), {"text": next(replies), "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}}
        )()

        res = runtime.run_turn("Do steps", user_id="alice", origin="user")
        assert res["text"] == "All done."
        assert target_file.read_text(encoding="utf-8") == "overwritten"

        # Check GET /audit
        r_aud = requests.get(
            f"{daemon.base_url}/audit",
            headers={"Authorization": f"Bearer {alice_tok}"},
            timeout=5.0,
        )
        assert r_aud.status_code == 200
        records = r_aud.json()["records"]
        decisions = {r["decision"] for r in records}
        assert "ALLOW" in decisions
        assert "ASK" in decisions
        assert "DENY" in decisions
        assert all("args_hash" in r and "turn_id" in r and "timestamp" in r for r in records)

        # Undo restores original content via CLI `furinaos undo <id>`
        undo_dir = tmp_path / "users" / "alice" / "undo"
        metas = list(undo_dir.glob("*.meta.json"))
        assert len(metas) >= 1
        undo_id = metas[0].name.replace(".meta.json", "")

        from furinaos import main as cli_main

        assert cli_main(["audit", "tail", "--user", "alice"]) == 0
        assert cli_main(["undo", undo_id, "--user", "alice"]) == 0
        assert target_file.read_text(encoding="utf-8") == "original content"
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()

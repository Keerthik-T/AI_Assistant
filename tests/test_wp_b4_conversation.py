import copy
import json

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from tests.fake_ollama import start_fake_ollama_server


def test_wp_b4_rolling_summary_over_long_session_and_progress_narration_events(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    ollama_srv, ollama_host, _ = start_fake_ollama_server()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = ollama_host
    cfg["llm"]["model"] = "gemma4:e2b"

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    try:
        sess = runtime.get_session("alice")
        seen_prompts = []

        # Run 8 turns; turn 1 mentions "Project Orion deadline is March 3"
        for i in range(8):
            msg = "Project Orion deadline is March 3." if i == 0 else f"Chitchat turn {i}"
            sess.llm.chat = lambda msgs, tools=None, options=None, _i=i: (
                seen_prompts.append(json.dumps(msgs))
                or type("R", (), {"text": json.dumps({"answer": f"Noted turn {_i}."}), "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}})()
            )
            runtime.run_turn(msg, user_id="alice", origin="user")

        # On turn 9, rolling summary must still retain "Project Orion" even though >6 turns passed!
        sess.llm.chat = lambda msgs, tools=None, options=None: (
            seen_prompts.append(json.dumps(msgs))
            or type("R", (), {"text": '{"answer": "Orion is March 3."}', "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}})()
        )
        runtime.run_turn("And the one before that—when is Orion?", user_id="alice", origin="user")
        assert "Project Orion" in seen_prompts[-1]

        # Progress narration events on tool calls (<10 words each, before final token)
        events = []
        replies = iter(
            [
                json.dumps({"tool": "search_everything", "args": {"query": "Orion"}}),
                '{"answer": "Found Orion."}',
            ]
        )
        sess.llm.chat = lambda msgs, tools=None, options=None: type(
            "R", (), {"text": next(replies), "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}}
        )()
        runtime.run_turn("Search Orion", user_id="alice", origin="user", event_callback=lambda ev, data: events.append((ev, data)))
        prog = [d["text"] for e, d in events if e == "progress"]
        assert len(prog) >= 1
        assert all(len(p.split()) < 10 for p in prog)
        ev_names = [e for e, _ in events]
        assert ev_names.index("progress") < ev_names.index("token")
    finally:
        ollama_srv.shutdown()
        ollama_srv.server_close()

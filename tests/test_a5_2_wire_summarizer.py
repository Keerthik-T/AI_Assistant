import copy
import json
import re
import time

from config_loader import DEFAULT_CONFIG
from core.mail_calendar import MailCalendarStore
from core.runtime import CoreRuntime
from tests.fake_ollama import start_fake_ollama_server


def test_a5_2_mail_summarize_inbox_200_msgs_through_runtime_with_small_ctx_and_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    ollama_srv, ollama_host, _ = start_fake_ollama_server()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = ollama_host
    cfg["llm"]["model"] = "gemma4:e2b"
    cfg["llm"]["ollama"]["num_ctx"] = 256
    cfg["network"]["mode"] = "offline"

    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    try:
        sess = runtime.get_session("alice")
        mc = MailCalendarStore(sess.ctx.root, user_id="alice")
        try:
            for i in range(200):
                raw = (
                    f"From: sender{i}@example.com\r\n"
                    f"To: alice@example.com\r\n"
                    f"Subject: Project Update {i}\r\n"
                    f"Message-ID: <m-{i}@ex>\r\n"
                    f"\r\n"
                    f"Quarterly status note number {i} for project alpha."
                ).encode("utf-8")
                mc.ingest_raw_email(raw, unread=True)
        finally:
            mc.close()

        valid_ids = {f"<m-{i}@ex>" for i in range(200)}
        ctx_limit_chars = 256 * 4

        tool_call_reply = json.dumps({"tool": "mail_summarize_inbox", "args": {"days": 7, "unread_only": True}})
        call_sizes = []

        def fake_chat(msgs, tools=None, options=None):
            # If this is a summarizer call (single user prompt), check ctx_len budget!
            joined = "\n".join(str(m.get("content", "")) for m in msgs)
            if "preserving exact [ID] citations" in joined:
                call_sizes.append(len(joined))
                assert len(joined) <= ctx_limit_chars, f"Summarizer exceeded ctx_len: {len(joined)}"
                # Echo first <m-N@ex> found
                m = re.search(r"<m-\d+@ex>", joined)
                cite = m.group(0) if m else ""
                return type("R", (), {"text": f"Summary {cite}", "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}})()
            # Main turn loop: first call triggers mail_summarize_inbox, second returns final answer echoing tool output
            if not any(m.get("role") == "tool" or "[TOOL RESULT" in str(m.get("content", "")) for m in msgs):
                return type("R", (), {"text": tool_call_reply, "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}})()
            # Return final answer citing what mail_summarize_inbox produced
            last_content = str(msgs[-1].get("content", ""))
            return type("R", (), {"text": json.dumps({"answer": last_content}), "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}})()

        sess.llm.chat = fake_chat
        res = runtime.run_turn("Summarize my unread mail", user_id="alice", origin="user")
        assert len(call_sizes) > 1, "Expected map-reduce summarizer to be called in chunks"
        cited = re.findall(r"<m-\d+@ex>", res["text"])
        assert len(cited) >= 1
        for cid in cited:
            assert cid in valid_ids
    finally:
        ollama_srv.shutdown()
        ollama_srv.server_close()

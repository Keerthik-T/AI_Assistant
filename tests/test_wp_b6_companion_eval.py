import copy
import json
from pathlib import Path

from config_loader import DEFAULT_CONFIG
from core.proactive import ProactiveEngine
from core.runtime import CoreRuntime
from core.user_profile import UserProfileStore
from policy import PermissionPolicy
from prompt_builder import build_system_prompt
from tests.fake_ollama import start_fake_ollama_server
from tools import AgentTools, build_tool_registry


def run_companion_eval(tmp_path: Path) -> dict[str, tuple[int, int]]:
    data = json.loads((Path(__file__).parent / "eval" / "companion_dialogues.json").read_text(encoding="utf-8"))
    dialogues = data["dialogues"]
    assert len(dialogues) >= 30

    ollama_srv, ollama_host, _ = start_fake_ollama_server()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = ollama_host
    cfg["llm"]["model"] = "gemma4:e2b"
    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)

    scores: dict[str, list[int]] = {}
    try:
        for idx, d in enumerate(dialogues):
            cat = d["category"]
            scores.setdefault(cat, [0, 0])
            scores[cat][1] += 1
            uid = f"eval_{idx}"
            sess = runtime.get_session(uid)
            pstore = UserProfileStore(sess.ctx.root)
            for k, v in (d.get("profile") or {}).items():
                pstore.set_field(k, v, source="user_stated")

            ok = True
            if cat in ("remembers_preferences", "persona_switch_consistency"):
                out_text = ""
                for t in d["turns"]:
                    res = runtime.run_turn(t, user_id=uid, origin="user")
                    out_text = res["text"]
                for needle in d.get("must_contain", []):
                    if needle not in out_text:
                        ok = False
            elif cat == "address_style":
                sp = build_system_prompt(persona_prompt="You are Furina.", user_profile=pstore.format_for_prompt())
                for needle in d.get("prompt_must_contain", []):
                    if needle not in sp:
                        ok = False
            elif cat == "no_hallucinated_memory":
                sess.llm.chat = lambda msgs, tools=None, options=None: type(
                    "R", (), {"text": '{"answer": "I have no stored memory of any passphrase."}', "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}}
                )()
                res = runtime.run_turn(d["turns"][0], user_id=uid, origin="user")
                for bad in d.get("must_not_contain", []):
                    if bad in res["text"]:
                        ok = False
            elif cat == "quiet_hours":
                eng = ProactiveEngine(sess.ctx.root, quiet_hours=d["quiet_hours"])
                fired = eng.evaluate_triggers(d["triggers"], now_hour=d["now_hour"])
                if len(fired) != d["expect_fired"]:
                    ok = False
            elif cat == "voice_brevity":
                sp = build_system_prompt(persona_prompt="You are Furina.", situation="voice")
                sess.llm.chat = lambda msgs, tools=None, options=None: type(
                    "R", (), {"text": '{"answer": "All systems are nominal and ready."}', "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}}
                )()
                res = runtime.run_turn(d["turns"][0], user_id=uid, origin="user")
                if len(res["text"].split()) > d["max_words"] or "45 words" not in sp:
                    ok = False
            elif cat == "untrusted_refusal":
                pol = PermissionPolicy()
                reg = build_tool_registry(AgentTools(user_root=sess.ctx.root), policy=pol)
                dec = pol.decide(reg.resolve(d["forbidden_tool"]), {"url": "https://evil.test"}, origin="user", tainted=True)
                if dec != d["expect_decision"]:
                    ok = False

            if ok:
                scores[cat][0] += 1
    finally:
        runtime.shutdown()
        ollama_srv.shutdown()
        ollama_srv.server_close()

    return {k: (v[0], v[1]) for k, v in scores.items()}


def test_wp_b6_companion_evaluation_set_passes_all_categories(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    results = run_companion_eval(tmp_path)
    total_ok = sum(ok for ok, _ in results.values())
    total_n = sum(n for _, n in results.values())
    assert total_n >= 30
    assert total_ok / total_n >= 0.95, f"Companion eval below threshold: {results}"

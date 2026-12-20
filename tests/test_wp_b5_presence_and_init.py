import copy
import json

from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.user_profile import UserProfileStore
from furinaos import main as cli_main
from tests.fake_ollama import start_fake_ollama_server


def test_wp_b5_presence_events_and_init_wizard_no_overwrite(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    ollama_srv, ollama_host, _ = start_fake_ollama_server()

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = ollama_host
    cfg["llm"]["model"] = "gemma4:e2b"
    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    try:
        events = []
        sess = runtime.get_session("alice")
        sess.llm.chat = lambda msgs, tools=None, options=None: type(
            "R", (), {"text": '{"answer": "Hi!"}', "tool_calls": [], "model": "gemma4:e2b", "raw_meta": {}}
        )()
        runtime.run_turn("Hello", user_id="alice", origin="user", event_callback=lambda ev, d: events.append((ev, d)))
        pres = [d["state"] for e, d in events if e == "presence"]
        assert "thinking" in pres
        assert pres[-1] == "idle"
    finally:
        ollama_srv.shutdown()
        ollama_srv.server_close()

    # furinaos init writes valid per-user config + profile, runs doctor
    rc = cli_main(
        [
            "init",
            "--user",
            "bob",
            "--name",
            "Bob",
            "--address-style",
            "Mr. Bob",
            "--persona",
            "furina",
            "--quiet-hours",
            "22:00-07:00",
            "--non-interactive",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Sandbox:" in out

    bob_root = tmp_path / "users" / "bob"
    assert (bob_root / "init_config.json").exists()
    p = UserProfileStore(bob_root).get_profile()
    assert p["fields"]["preferred_name"]["value"] == "Bob"
    assert p["fields"]["address_style"]["value"] == "Mr. Bob"

    # Re-running without confirmation/force must NOT overwrite
    rc2 = cli_main(["init", "--user", "bob", "--name", "Changed", "--non-interactive"])
    assert rc2 != 0
    p2 = UserProfileStore(bob_root).get_profile()
    assert p2["fields"]["preferred_name"]["value"] == "Bob"

    # With --force it overwrites
    rc3 = cli_main(["init", "--user", "bob", "--name", "Changed", "--non-interactive", "--force"])
    assert rc3 == 0
    p3 = UserProfileStore(bob_root).get_profile()
    assert p3["fields"]["preferred_name"]["value"] == "Changed"

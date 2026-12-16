import concurrent.futures
import copy
import json

import pytest

from clients.api_client import DaemonAPIClient
from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonAlreadyRunningError, DaemonServer
from core.user_context import UserContext
from tests.fake_ollama import start_fake_ollama_server


def _fake_cfg(host: str) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"
    return cfg


def test_core_runtime_constructs_for_real_and_runs_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    try:
        state.next_reply = '{"answer": "Hello from CoreRuntime!"}'
        runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
        events = []
        res = runtime.run_turn(
            "Hi there",
            user_id="default",
            event_callback=lambda ev, data: events.append((ev, data)),
        )
        assert res["text"] == "Hello from CoreRuntime!"
        assert any(ev == "token" for ev, _ in events)
        assert (tmp_path / "users" / "default" / "conversations.db").exists()
        runtime.shutdown()
    finally:
        server.shutdown()
        server.server_close()


def test_two_users_have_isolated_memory_history_and_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    try:
        runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)

        # Isolated settings
        runtime.set_model("llama3.2:3b", user_id="alice")
        assert runtime.list_models(user_id="alice")["current"] == "llama3.2:3b"
        assert runtime.list_models(user_id="bob")["current"] == "gemma4:e2b"

        runtime.set_persona("furina", user_id="alice")

        # Isolated memories
        runtime.remember("Alice likes green tea", user_id="alice")
        runtime.remember("Bob likes black coffee", user_id="bob")
        alice_mems = [m["text"] for m in runtime.list_memories(user_id="alice")]
        bob_mems = [m["text"] for m in runtime.list_memories(user_id="bob")]
        assert any("green tea" in m for m in alice_mems)
        assert not any("black coffee" in m for m in alice_mems)
        assert any("black coffee" in m for m in bob_mems)
        assert not any("green tea" in m for m in bob_mems)

        # Isolated conversation history
        state.next_reply = '{"answer": "Hi Alice"}'
        runtime.run_turn("Alice turn 1", user_id="alice")
        state.next_reply = '{"answer": "Hi Bob"}'
        runtime.run_turn("Bob turn 1", user_id="bob")

        alice_hist = runtime.get_history(user_id="alice")
        bob_hist = runtime.get_history(user_id="bob")
        assert alice_hist == [("Alice turn 1", "Hi Alice")]
        assert bob_hist == [("Bob turn 1", "Hi Bob")]

        runtime.shutdown()
    finally:
        server.shutdown()
        server.server_close()


def test_startup_migrates_legacy_data_dir_non_destructively(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    # Create legacy single-user layout in tmp_path
    (tmp_path / "settings.json").write_text(
        json.dumps({"model": "llama3.2:3b"}), encoding="utf-8"
    )
    (tmp_path / "profile.yaml").write_text('name: "LegacyUser"\n', encoding="utf-8")
    (tmp_path / "reminders.json").write_text(
        json.dumps([{"id": "abc123", "message": "Stretch", "due_ts": 9999999999.0, "due_str": "2099-01-01", "triggered": False}]),
        encoding="utf-8",
    )
    (tmp_path / "memory_db").mkdir()
    (tmp_path / "memory_db" / "marker.txt").write_text("keep", encoding="utf-8")

    server, host, _ = start_fake_ollama_server()
    try:
        runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
        ctx = UserContext("default", base_dir=tmp_path)
        assert ctx.settings_path.exists()
        assert json.loads(ctx.settings_path.read_text(encoding="utf-8"))["model"] == "llama3.2:3b"
        assert ctx.profile_path.exists()
        assert "LegacyUser" in ctx.profile_path.read_text(encoding="utf-8")
        assert ctx.reminders_path.exists()
        assert (ctx.memory_dir / "marker.txt").exists()
        # Non-destructive: legacy files still exist
        assert (tmp_path / "settings.json").exists()
        assert (tmp_path / "memory_db" / "marker.txt").exists()
        runtime.shutdown()
    finally:
        server.shutdown()
        server.server_close()


def test_daemon_lock_refuses_second_daemon_and_supports_simultaneous_clients(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    daemon = DaemonServer(
        runtime=CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path),
        host="127.0.0.1",
        port=0,
        data_root=tmp_path,
    ).start()
    try:
        with pytest.raises(DaemonAlreadyRunningError):
            DaemonServer(
                runtime=CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path),
                host="127.0.0.1",
                port=0,
                data_root=tmp_path,
            ).start()

        state.next_reply = '{"answer": "Daemon reply"}'
        terminal_client = DaemonAPIClient(daemon.base_url, token=daemon.token, user_id="default")
        gui_client = DaemonAPIClient(daemon.base_url, token=daemon.token, user_id="default")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(terminal_client.chat, "Hello from terminal")
            f2 = pool.submit(gui_client.chat, "Hello from GUI")
            r1 = f1.result(timeout=15)
            r2 = f2.result(timeout=15)

        assert r1["text"] == "Daemon reply"
        assert r2["text"] == "Daemon reply"
        assert len(terminal_client.history()) == 2
        assert gui_client.models()["current"] == "gemma4:e2b"
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()

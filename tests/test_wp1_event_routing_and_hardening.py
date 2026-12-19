import concurrent.futures
import copy
import json
from pathlib import Path
import threading
import time

import pytest
import requests

from clients.api_client import DaemonAPIClient
from config_loader import DEFAULT_CONFIG
from core.runtime import CoreRuntime
from core.server import DaemonAlreadyRunningError, DaemonLock, DaemonServer
from tests.fake_ollama import start_fake_ollama_server


def _fake_cfg(host: str) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["ollama"]["host"] = host
    cfg["llm"]["model"] = "gemma4:e2b"
    return cfg


def test_wp1_concurrent_chat_streams_receive_disjoint_events(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
    daemon = DaemonServer(
        runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path
    ).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        bob_tok = daemon.create_user_token("bob")

        alice_events = []
        bob_events = []
        global_events = []
        runtime.add_listener(lambda ev, data: global_events.append((ev, data)))

        state.next_reply = '{"answer": "Reply for turn"}'
        alice_client = DaemonAPIClient(daemon.base_url, token=alice_tok, user_id="alice")
        bob_client = DaemonAPIClient(daemon.base_url, token=bob_tok, user_id="bob")

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(
                alice_client.chat,
                "Hello from alice",
                on_event=lambda ev, data: alice_events.append((ev, data)),
            )
            fb = pool.submit(
                bob_client.chat,
                "Hello from bob",
                on_event=lambda ev, data: bob_events.append((ev, data)),
            )
            fa.result(timeout=15)
            fb.result(timeout=15)

        assert any(ev == "token" for ev, _ in alice_events)
        assert any(ev == "token" for ev, _ in bob_events)
        assert all(
            (data.get("user_id") in (None, "alice"))
            for ev, data in alice_events
            if ev != "done"
        )
        assert all(
            (data.get("user_id") in (None, "bob"))
            for ev, data in bob_events
            if ev != "done"
        )
        # Global listeners must not receive per-turn token events
        assert not any(ev == "token" for ev, _ in global_events)
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()


def test_wp1_per_user_token_isolation_and_confirmations(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
    daemon = DaemonServer(
        runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path
    ).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        bob_tok = daemon.create_user_token("bob")

        runtime.remember("Bob secret note", user_id="bob")
        runtime.remember("Alice own note", user_id="alice")

        # Alice tries to spoof X-Furina-User: bob and ?user_id=bob
        resp = requests.get(
            f"{daemon.base_url}/memories",
            headers={
                "Authorization": f"Bearer {alice_tok}",
                "X-Furina-User": "bob",
            },
            params={"user_id": "bob"},
            timeout=5.0,
        )
        assert resp.status_code == 200
        mems = [m["text"] for m in resp.json().get("memories", [])]
        assert any("Alice own note" in m for m in mems)
        assert not any("Bob secret note" in m for m in mems)

        # Bob starts a turn requiring confirmation (execute tool)
        state.next_reply = '{"tool": "execute", "args": {"command": "echo hi"}}'
        bob_confirm_id = {}
        confirm_seen = threading.Event()
        bob_answered = threading.Event()

        def bob_on_event(ev, data):
            if ev == "confirmation_request":
                bob_confirm_id["id"] = data["request_id"]
                assert data["user_id"] == "bob"
                state.next_reply = '{"answer": "Done"}'
                confirm_seen.set()

        def bob_stream_chat():
            with requests.post(
                f"{daemon.base_url}/chat",
                headers={"Authorization": f"Bearer {bob_tok}"},
                json={"prompt": "run echo"},
                stream=True,
                timeout=15.0,
            ) as r:
                for line in r.iter_lines(chunk_size=1, decode_unicode=True):
                    if not line:
                        continue
                    msg = json.loads(line)
                    bob_on_event(msg.get("event", ""), msg.get("data") or {})
                    if msg.get("event") == "done":
                        bob_answered.set()
                        break

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(bob_stream_chat)
            assert confirm_seen.wait(timeout=10.0)
            req_id = bob_confirm_id["id"]

            # Alice tries to answer Bob's confirmation -> must be rejected
            bad_resp = requests.post(
                f"{daemon.base_url}/confirmations/{req_id}",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"allowed": True},
                timeout=5.0,
            )
            assert bad_resp.status_code == 403

            # Bob answers his own confirmation -> succeeds
            ok_resp = requests.post(
                f"{daemon.base_url}/confirmations/{req_id}",
                headers={"Authorization": f"Bearer {bob_tok}"},
                json={"allowed": False},
                timeout=5.0,
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["ok"] is True
            fut.result(timeout=15.0)
            assert bob_answered.is_set()
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()


def test_wp1_origin_forced_user_and_export_path_traversal_blocked(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
    daemon = DaemonServer(
        runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path
    ).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        # Client sends origin="system"; server must force origin="user"
        # (/help is only handled when origin == "user")
        client = DaemonAPIClient(daemon.base_url, token=alice_tok, user_id="alice")
        res = client.chat("/help", origin="system")
        assert res["route"] == "command"
        assert "Commands:" in res["text"]

        # Export ignores client path traversal
        evil_target = tmp_path / "pwned.json"
        saved_path = Path(client.export_history(path=str(evil_target)))
        assert not evil_target.exists()
        user_exports_dir = (tmp_path / "users" / "alice" / "exports").resolve()
        assert saved_path.resolve().parent == user_exports_dir
        assert saved_path.exists()
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()


def test_wp1_body_cap_and_cli_user_add_and_lock_pid_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    # CLI `furinaos user add` creates hashed token in tokens.json and prints once
    from furinaos import main as cli_main

    rc = cli_main(["user", "add", "charlie"])
    assert rc == 0
    tokens_file = tmp_path / "tokens.json"
    assert tokens_file.exists()
    raw_tokens_json = tokens_file.read_text(encoding="utf-8")
    assert "charlie" in raw_tokens_json

    # Atomic lock & PID reuse: stale lock with wrong create_time can be reclaimed
    lock = DaemonLock(tmp_path)
    lock.lock_path.write_text(
        json.dumps({"pid": 999999, "create_time": 1.0, "host": "127.0.0.1", "port": 1}),
        encoding="utf-8",
    )
    lock.acquire("127.0.0.1", 12345)
    try:
        lock2 = DaemonLock(tmp_path)
        with pytest.raises(DaemonAlreadyRunningError):
            lock2.acquire("127.0.0.1", 12346)
    finally:
        lock.release()

    # Body > 1 MB rejected
    server, host, _ = start_fake_ollama_server()
    runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
    daemon = DaemonServer(
        runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path
    ).start()
    try:
        tok = daemon.create_user_token("alice")
        big_body = json.dumps({"prompt": "a" * (1024 * 1024 + 64)})
        resp = requests.post(
            f"{daemon.base_url}/chat",
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json",
            },
            data=big_body,
            timeout=5.0,
        )
        assert resp.status_code == 413
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()


def test_wp1_concurrent_turn_does_not_interleave_during_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, state = start_fake_ollama_server()
    runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)

    confirm_entered = threading.Event()
    allow_confirm = threading.Event()

    def slow_confirm(title, message):
        state.next_reply = '{"answer": "First done"}'
        confirm_entered.set()
        allow_confirm.wait(timeout=5.0)
        return False

    runtime.set_confirm_callback(slow_confirm)
    try:
        state.next_reply = '{"tool": "execute", "args": {"command": "echo 1"}}'
        order = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(lambda: (runtime.run_turn("first", user_id="alice"), order.append("first")))
            assert confirm_entered.wait(timeout=5.0)
            f2 = pool.submit(lambda: (runtime.run_turn("second", user_id="alice"), order.append("second")))
            time.sleep(0.2)
            assert order == []  # second turn must wait for first turn's lock
            allow_confirm.set()
            f1.result(timeout=10.0)
            f2.result(timeout=10.0)
        assert order == ["first", "second"]
        hist = runtime.get_history(user_id="alice")
        assert [u for u, _ in hist] == ["first", "second"]
    finally:
        runtime.shutdown()
        server.shutdown()
        server.server_close()


def test_wp1_events_stream_filters_by_user(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))
    server, host, _ = start_fake_ollama_server()
    runtime = CoreRuntime(cfg=_fake_cfg(host), data_root=tmp_path)
    daemon = DaemonServer(
        runtime=runtime, host="127.0.0.1", port=0, data_root=tmp_path
    ).start()
    try:
        alice_tok = daemon.create_user_token("alice")
        received = []
        ready = threading.Event()

        def read_events():
            with requests.get(
                f"{daemon.base_url}/events",
                headers={"Authorization": f"Bearer {alice_tok}"},
                stream=True,
                timeout=5.0,
            ) as resp:
                assert resp.status_code == 200
                ready.set()
                for line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                    if line:
                        received.append(json.loads(line))
                        if len(received) >= 1:
                            break

        t = threading.Thread(target=read_events, daemon=True)
        t.start()
        assert ready.wait(timeout=3.0)
        runtime._on_reminder_due("bob", "Bob reminder")
        runtime._on_reminder_due("alice", "Alice reminder")
        t.join(timeout=3.0)
        assert len(received) == 1
        assert received[0]["event"] == "reminder_due"
        assert received[0]["data"]["user_id"] == "alice"
        assert received[0]["data"]["message"] == "Alice reminder"
    finally:
        daemon.stop()
        server.shutdown()
        server.server_close()


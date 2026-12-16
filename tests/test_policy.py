import os
import types

import pytest

from tool_registry import ToolRegistry, ToolSpec


def test_delete_item_denied_without_approval_leaves_file(tmp_path, monkeypatch):
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry

    target = tmp_path / "important.txt"
    target.write_text("keep me", encoding="utf-8")

    called = []
    send2trash = pytest.importorskip("send2trash")

    monkeypatch.setattr(send2trash, "send2trash", lambda p: called.append(p))

    tools = AgentTools()
    policy = PermissionPolicy(confirm_callback=lambda t, m: False)
    registry = build_tool_registry(tools, policy=policy)

    route, out = registry.dispatch("delete_item", {"path": str(target)}, origin="user")
    assert target.exists()
    assert called == []
    assert "denied" in out.lower() or "blocked" in out.lower()


def test_delete_item_with_approval_calls_send2trash_once(tmp_path, monkeypatch):
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry

    target = tmp_path / "trash_me.txt"
    target.write_text("bye", encoding="utf-8")

    called = []
    send2trash = pytest.importorskip("send2trash")

    monkeypatch.setattr(send2trash, "send2trash", lambda p: called.append(p))

    tools = AgentTools()
    prompts = []

    def approve(title, msg):
        prompts.append((title, msg))
        return True

    policy = PermissionPolicy(confirm_callback=approve)
    registry = build_tool_registry(tools, policy=policy)

    route, out = registry.dispatch("delete_item", {"path": str(target)}, origin="user")
    assert len(called) == 1
    assert str(target) in prompts[0][1]


def test_kill_denied_means_no_kill(monkeypatch):
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry

    killed = []

    class FakeProc:
        def __init__(self, name):
            self.info = {"name": name}

        def kill(self):
            killed.append(self.info["name"])

    import psutil

    monkeypatch.setattr(
        psutil,
        "process_iter",
        lambda attrs=None: [FakeProc("notepad.exe"), FakeProc("notepad_helper.exe")],
    )

    tools = AgentTools()
    prompts = []

    def deny(title, msg):
        prompts.append(msg)
        return False

    policy = PermissionPolicy(confirm_callback=deny)
    registry = build_tool_registry(tools, policy=policy)

    route, out = registry.dispatch(
        "manage_processes", {"action": "kill", "name": "notepad.exe"}, origin="user"
    )
    assert killed == []
    assert len(prompts) == 1
    assert "notepad.exe" in prompts[0]


def test_restart_denied_means_no_subprocess(monkeypatch):
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry
    import subprocess

    ran = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: ran.append(a))

    tools = AgentTools()
    policy = PermissionPolicy(confirm_callback=lambda t, m: False)
    registry = build_tool_registry(tools, policy=policy)

    route, out = registry.dispatch("system_power", {"action": "restart"}, origin="user")
    assert ran == []
    assert "denied" in out.lower() or "blocked" in out.lower()


def test_origin_reminder_plus_execute_is_deny(monkeypatch):
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry

    tools = AgentTools()
    confirm_called = []
    policy = PermissionPolicy(
        confirm_callback=lambda t, m: confirm_called.append(True) or True
    )
    registry = build_tool_registry(tools, policy=policy)

    spec = registry.resolve("execute")
    assert policy.decide(spec, {"command": "echo hi"}, origin="reminder") == "DENY"

    route, out = registry.dispatch("execute", {"command": "echo hi"}, origin="reminder")
    assert confirm_called == []
    assert "denied" in out.lower()


def test_push_github_ignores_llm_token_and_logs_security_event(monkeypatch):
    from guardrails import SecurityGuardrails
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry
    import requests

    monkeypatch.setenv("FURINAOS_GITHUB_TOKEN", "env-secret-tok")
    seen_headers = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"sha": "abc"}

    def fake_get(url, headers=None, **kw):
        seen_headers.append(headers)
        return FakeResp()

    def fake_put(url, headers=None, json=None, **kw):
        seen_headers.append(headers)
        return FakeResp()

    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(requests, "put", fake_put)

    sg = SecurityGuardrails()
    tools = AgentTools()
    policy = PermissionPolicy(confirm_callback=lambda t, m: True)
    registry = build_tool_registry(tools, guardrails=sg, policy=policy)

    # token must not be in schema/prompt
    spec = registry.resolve("push_github")
    assert "token" not in spec.params_schema
    assert "token" not in (spec.prompt_hint or "")

    registry.dispatch(
        "push_github",
        {
            "repo": "u/r",
            "filepath": "a.txt",
            "content": "hi",
            "commit_msg": "msg",
            "token": "llm-injected-token",
        },
        origin="user",
    )
    assert all(h["Authorization"] == "token env-secret-tok" for h in seen_headers)
    assert any("token" in e["details"].lower() for e in sg.security_logs)


def test_confirmation_timeout_or_non_tty_denies(monkeypatch):
    from confirmation import ConfirmationBroker
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry

    broker = ConfirmationBroker()
    policy = PermissionPolicy(
        confirm_callback=lambda t, m: broker.request(t, m, timeout=0.01)
    )
    tools = AgentTools()
    registry = build_tool_registry(tools, policy=policy)

    route, out = registry.dispatch(
        "write_file", {"filepath": "x.txt", "content": "1"}, origin="user"
    )
    assert "denied" in out.lower() or "blocked" in out.lower()

    # Non-interactive TTY with no callback -> DENY
    non_tty_policy = PermissionPolicy(confirm_callback=None, is_interactive=False)
    spec = registry.resolve("write_file")
    assert non_tty_policy.decide(spec, {"filepath": "x.txt"}, origin="user") == "ASK"
    allowed, _ = non_tty_policy.authorize(spec, {"filepath": "x.txt"}, origin="user")
    assert allowed is False


def test_read_file_outside_allowlist_asks(tmp_path):
    from policy import PermissionPolicy
    from tools import AgentTools, build_tool_registry

    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    inside = allowed_dir / "ok.txt"
    inside.write_text("ok", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    asked = []
    policy = PermissionPolicy(
        allowed_dirs=[str(allowed_dir)],
        confirm_callback=lambda t, m: asked.append(m) or False,
    )
    tools = AgentTools()
    registry = build_tool_registry(tools, policy=policy)

    spec = registry.resolve("read_file")
    assert policy.decide(spec, {"filepath": str(inside)}, origin="user") == "ALLOW"
    assert policy.decide(spec, {"filepath": str(outside)}, origin="user") == "ASK"

    _, out_in = registry.dispatch("read_file", {"filepath": str(inside)}, origin="user")
    assert out_in == "ok"
    assert asked == []

    _, out_out = registry.dispatch("read_file", {"filepath": str(outside)}, origin="user")
    assert len(asked) == 1
    assert "denied" in out_out.lower()

import ast
import copy
import pathlib
import socket

import pytest

from config_loader import DEFAULT_CONFIG
from core.egress import EgressBlockedError
from llm_engine import LLMEngine
from llm_provider import ChatResult, HealthStatus, LLMProvider
from ollama_provider import OllamaProvider
from providers.openai_compatible import OpenAICompatibleProvider
from settings_store import SettingsStore
from tools import AgentTools


ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_wp4_ast_forbids_direct_network_imports_outside_egress_and_http():
    allowed = {"core/egress.py", "providers/_http.py"}
    forbidden_modules = {"requests", "ddgs", "youtube_transcript_api"}
    violations = []

    for p in sorted(ROOT.rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        parts = pathlib.Path(rel).parts
        if any(part in (".venv", "venv", "__pycache__", ".git", "tests") for part in parts):
            continue
        if rel in allowed:
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "urllib.request" or alias.name.split(".")[0] in forbidden_modules:
                        violations.append(f"{rel}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                if (
                    node.module == "urllib.request"
                    or (node.module == "urllib" and any(a.name == "request" for a in node.names))
                    or node.module.split(".")[0] in forbidden_modules
                ):
                    violations.append(f"{rel}: from {node.module} import ...")

    assert violations == [], f"Direct network imports forbidden outside core/egress.py and providers/_http.py: {violations}"


def test_wp4_offline_mode_blocks_remote_providers_and_tools_with_zero_sockets(
    tmp_path, monkeypatch
):
    attempts = []

    def spy_connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else ""
        if host not in ("127.0.0.1", "::1", "localhost"):
            attempts.append(address)
        raise AssertionError(f"Unexpected socket connect attempt to {address}")

    monkeypatch.setattr(socket.socket, "connect", spy_connect)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["network"] = {"mode": "offline"}

    # Remote Ollama host blocked
    remote_ollama = OllamaProvider(host="https://ollama.example.com", cfg=cfg)
    with pytest.raises(EgressBlockedError):
        remote_ollama.chat([{"role": "user", "content": "hi"}])

    # Remote OpenAI-compatible provider blocked
    remote_oai = OpenAICompatibleProvider(
        base_url="https://api.openai.com/v1", api_key="sk-test", cfg=cfg
    )
    with pytest.raises(EgressBlockedError):
        remote_oai.chat([{"role": "user", "content": "hi"}])

    # Network tools blocked (both via AgentTools and directly on EgressGate)
    tools = AgentTools(cfg=cfg)
    assert "offline mode" in tools.web_search("python").lower()
    assert "offline mode" in tools.get_weather("Seattle").lower()
    assert "offline mode" in tools.watch_youtube("https://www.youtube.com/watch?v=dQw4w9WgXcQ").lower()
    with pytest.raises(EgressBlockedError):
        tools.egress_gate.ddgs_text("python")
    with pytest.raises(EgressBlockedError):
        tools.egress_gate.youtube_transcript("dQw4w9WgXcQ")

    assert attempts == []


def test_wp4_data_class_routing_refuses_local_only_on_remote_provider(tmp_path):
    class _RemoteProvider(LLMProvider):
        is_local = False

        def chat(self, messages, tools=None, options=None):
            return ChatResult(text='{"answer": "ok"}')

        def list_models(self):
            return ["gpt-4o-mini"]

        def capabilities(self, model):
            return set()

        def health(self):
            return HealthStatus(ok=True, provider="openai", host="remote", models=["gpt-4o-mini"])

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    engine = LLMEngine(
        cfg=cfg,
        provider=_RemoteProvider(),
        settings=SettingsStore(tmp_path / "settings.json"),
    )
    with pytest.raises(PermissionError, match="local_only"):
        engine.chat([{"role": "user", "content": "hi"}], data_classes=["memory"])

    # Allowed when explicitly listed in routing.allow_remote
    cfg_allow = copy.deepcopy(DEFAULT_CONFIG)
    cfg_allow["routing"] = {"local_only": ["email", "project", "memory"], "allow_remote": ["memory"]}
    engine_allow = LLMEngine(
        cfg=cfg_allow,
        provider=_RemoteProvider(),
        settings=SettingsStore(tmp_path / "settings2.json"),
    )
    res = engine_allow.chat([{"role": "user", "content": "hi"}], data_classes=["memory"])
    assert "ok" in res.text

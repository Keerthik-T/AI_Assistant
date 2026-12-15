import socket

import pytest

from llm_engine import LLMEngine
from llm_provider import LLMTimeoutError, LLMUnavailableError, ModelNotFoundError
from ollama_provider import OllamaProvider, normalize_ollama_host
from settings_store import SettingsStore
from tests.fake_ollama import start_fake_ollama_server


def test_host_normalization_variants(monkeypatch):
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    assert normalize_ollama_host("") == "http://localhost:11434"
    assert normalize_ollama_host("localhost:11434") == "http://localhost:11434"
    assert normalize_ollama_host("http://192.168.1.5:11434") == "http://192.168.1.5:11434"
    assert normalize_ollama_host("0.0.0.0:11434") == "http://127.0.0.1:11434"
    monkeypatch.setenv("OLLAMA_HOST", "10.0.0.2:11434")
    assert normalize_ollama_host("") == "http://10.0.0.2:11434"


def test_fake_ollama_list_models_and_chat_success():
    server, host, state = start_fake_ollama_server()
    try:
        provider = OllamaProvider(host=host, default_model="gemma4:e2b")
        assert provider.list_models() == ["gemma4:e2b", "llama3.2:3b"]
        assert provider.capabilities("gemma4:e2b") == {"tools"}
        res = provider.chat([{"role": "user", "content": "hi"}])
        assert res.text == state.next_reply
        assert res.model == "gemma4:e2b"
        assert provider.health().ok is True
    finally:
        server.shutdown()


def test_connection_refused_gives_llm_unavailable():
    # Bind and close an ephemeral port so connection is guaranteed refused
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    provider = OllamaProvider(host=f"http://127.0.0.1:{port}", connect_timeout=1.0)
    with pytest.raises(LLMUnavailableError, match="ollama serve"):
        provider.list_models()


def test_missing_model_gives_model_not_found_with_installed_list():
    server, host, _ = start_fake_ollama_server()
    try:
        provider = OllamaProvider(host=host, default_model="missing:latest")
        with pytest.raises(ModelNotFoundError) as exc_info:
            provider.chat([{"role": "user", "content": "hi"}])
        msg = str(exc_info.value)
        assert "gemma4:e2b" in msg
        assert "ollama pull missing:latest" in msg
    finally:
        server.shutdown()


def test_timeout_gives_llm_timeout():
    server, host, state = start_fake_ollama_server()
    state.delay_seconds = 0.25
    try:
        provider = OllamaProvider(
            host=host, connect_timeout=1.0, read_timeout=0.05, default_model="gemma4:e2b"
        )
        with pytest.raises(LLMTimeoutError):
            provider.chat([{"role": "user", "content": "hi"}])
    finally:
        server.shutdown()


def test_model_switch_persists_across_restart_and_unloads_if_configured(tmp_path):
    server, host, state = start_fake_ollama_server()
    try:
        settings_file = tmp_path / "settings.json"
        cfg = {
            "llm": {
                "provider": "ollama",
                "model": "gemma4:e2b",
                "temperature": 0.7,
                "max_agent_steps": 5,
                "ollama": {
                    "host": host,
                    "connect_timeout": 2,
                    "read_timeout": 5,
                    "keep_alive": "10m",
                    "num_ctx": 4096,
                    "unload_previous_on_switch": True,
                },
                "model_profiles": {},
            }
        }
        engine1 = LLMEngine(cfg=cfg, settings=SettingsStore(settings_file))
        assert engine1.current_model == "gemma4:e2b"
        engine1.set_model("llama3.2:3b")
        assert engine1.current_model == "llama3.2:3b"
        assert any(
            req.get("model") == "gemma4:e2b" and req.get("keep_alive") == 0
            for req in state.chat_requests
        )

        # Simulate restart with fresh LLMEngine reading same settings.json
        engine2 = LLMEngine(cfg=cfg, settings=SettingsStore(settings_file))
        assert engine2.current_model == "llama3.2:3b"
    finally:
        server.shutdown()


def test_llm_cannot_trigger_model_switch(tmp_path):
    from tools import build_tool_registry

    class DummyTools:
        def __getattr__(self, name):
            return lambda *a, **kw: "ok"

    reg = build_tool_registry(DummyTools())
    route, out = reg.dispatch("set_model", {"model": "llama3.2:3b"})
    assert route == "chat"
    assert "Unknown tool" in out

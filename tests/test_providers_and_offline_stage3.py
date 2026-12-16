import copy
import socket

import pytest

from config_loader import DEFAULT_CONFIG, ConfigError, validate_config
from core.egress import EgressBlockedError, EgressGate
from core.hardware import probe_hardware
from core.runtime import CoreRuntime
from knowledge_indexer import KnowledgeIndexer
from llm_engine import LLMEngine
from llm_provider import ChatResult, HealthStatus, LLMProvider
from memory_manager import MemoryManager
from providers.embeddings import EmbeddingModelMismatchError
from providers.registry import ProviderRegistry, ProviderSpec, register_builtin_providers
from settings_store import SettingsStore
from tools import AgentTools


class _DummyProvider(LLMProvider):
    is_local = True

    def __init__(self, reply: str = '{"answer": "Offline dummy reply"}'):
        self.reply = reply

    def chat(self, messages, tools=None, options=None):
        return ChatResult(text=self.reply, model="dummy-1")

    def list_models(self):
        return ["dummy-1"]

    def capabilities(self, model):
        return set()

    def health(self):
        return HealthStatus(ok=True, provider="dummy", host="in-memory", models=["dummy-1"])


def test_offline_mode_zero_outbound_sockets_for_chat_memory_and_indexing(tmp_path, monkeypatch):
    monkeypatch.setenv("FURINAOS_HOME", str(tmp_path))

    # Block all outbound socket connections
    def fail_socket(*args, **kwargs):
        raise AssertionError("Outbound network connection attempted in offline mode!")

    monkeypatch.setattr(socket, "create_connection", fail_socket)

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["network"]["mode"] = "offline"
    cfg["llm"]["provider"] = "mock"

    # EgressGate blocks network tools without touching sockets
    tools = AgentTools(cfg=cfg)
    assert "offline mode" in tools.web_search("python").lower()
    assert "offline mode" in tools.get_weather("Tokyo").lower()
    assert "offline mode" in tools.watch_youtube("https://youtu.be/abc").lower()
    with pytest.raises(EgressBlockedError):
        EgressGate.from_config(cfg).check("fetch-models")

    # Memory remember + recall + folder indexing succeed offline
    mm = MemoryManager(db_path=str(tmp_path / "mem"), cfg=cfg)
    assert "Remembered:" in mm.remember("User works offline", source="user_stated")
    assert any("offline" in doc.lower() for doc in mm.recall("offline"))

    kb_dir = tmp_path / "kb"
    kb_dir.mkdir()
    (kb_dir / "notes.md").write_text("Offline RAG indexing works cleanly.", encoding="utf-8")
    stats = KnowledgeIndexer(collection=mm.kb_collection, kb_dir=kb_dir).sync()
    assert stats["added"] == 1

    # CoreRuntime chat turn succeeds offline with in-process provider
    runtime = CoreRuntime(cfg=cfg, data_root=tmp_path)
    sess = runtime.get_session("default")
    sess.llm = LLMEngine(cfg=cfg, provider=_DummyProvider(), settings=sess.settings)
    res = runtime.run_turn("Hello offline", user_id="default")
    assert res["text"] == "Offline dummy reply"
    runtime.shutdown()


def test_switching_providers_via_registry_needs_no_core_changes(tmp_path):
    reg = ProviderRegistry()
    register_builtin_providers(reg)
    reg.register(
        ProviderSpec(
            id="dummy_plugin",
            factory=lambda llm_cfg, p_cfg: _DummyProvider(
                reply=f'{{"answer": "from {p_cfg.get("tag", "plugin")}"}}'
            ),
            config_schema={"tag": "default"},
        )
    )

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["llm"]["provider"] = "dummy_plugin"
    cfg["llm"]["dummy_plugin"] = {"tag": "v1"}

    engine = LLMEngine(
        cfg=cfg,
        settings=SettingsStore(tmp_path / "settings.json"),
        registry=reg,
    )
    out = engine.chat([{"role": "user", "content": "hi"}])
    assert "from v1" in out.text


def test_config_rejects_secrets_in_provider_block():
    bad_cfg = copy.deepcopy(DEFAULT_CONFIG)
    bad_cfg["llm"]["openai_compatible"] = {"api_key": "sk-secret-do-not-commit"}
    with pytest.raises(ConfigError, match="Secrets are not allowed"):
        validate_config(bad_cfg)


def test_embedding_model_mismatch_and_re_embed(tmp_path):
    cfg1 = copy.deepcopy(DEFAULT_CONFIG)
    cfg1["embeddings"] = {"provider": "local_hash", "model": "local-hash-384"}
    mm1 = MemoryManager(db_path=str(tmp_path / "mem"), cfg=cfg1)
    mm1.remember("Fact one", source="user_stated")

    cfg2 = copy.deepcopy(DEFAULT_CONFIG)
    cfg2["embeddings"] = {"provider": "local_hash", "model": "other-embed-v2"}
    with pytest.raises(EmbeddingModelMismatchError):
        MemoryManager(db_path=str(tmp_path / "mem"), cfg=cfg2)

    # Re-embed updates collection metadata cleanly
    count = mm1.re_embed(cfg=cfg2)
    assert count >= 1
    mm2 = MemoryManager(db_path=str(tmp_path / "mem"), cfg=cfg2)
    assert mm2.embedding_model_id == "other-embed-v2"


def test_hardware_profile_probes_and_caches(tmp_path):
    cache = tmp_path / "hw.json"
    prof = probe_hardware(cache_path=cache, force_refresh=True)
    assert prof.cpu_count >= 1
    assert prof.ram_gb > 0
    assert cache.exists()
    cached = probe_hardware(cache_path=cache, force_refresh=False)
    assert cached == prof

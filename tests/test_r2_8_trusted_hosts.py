import copy

import pytest

from config_loader import DEFAULT_CONFIG
from core.egress import DataClassRoutingError, EgressBlockedError, EgressGate, is_trusted_host
from llm_engine import LLMEngine
from ollama_provider import OllamaProvider
from providers.openai_compatible import OpenAICompatibleProvider
from settings_store import SettingsStore


def test_r2_8_trusted_hosts_cidr_and_hostname_allowed_offline_and_local_routing(tmp_path):
    assert DEFAULT_CONFIG["network"]["trusted_hosts"] == []

    # Unlisted LAN host is NOT trusted -> blocked offline & is_local=False
    cfg_default = copy.deepcopy(DEFAULT_CONFIG)
    cfg_default["network"]["mode"] = "offline"
    assert is_trusted_host("http://192.168.1.50:11434", cfg_default["network"]["trusted_hosts"]) is False

    oai_untrusted = OpenAICompatibleProvider(base_url="http://192.168.1.50:8080/v1", cfg=cfg_default)
    assert oai_untrusted.is_local is False
    with pytest.raises(EgressBlockedError):
        oai_untrusted.chat([{"role": "user", "content": "hi"}])

    # Listed in network.trusted_hosts (CIDR or hostname) -> allowed offline & is_local=True
    cfg_trusted = copy.deepcopy(DEFAULT_CONFIG)
    cfg_trusted["network"] = {"mode": "offline", "trusted_hosts": ["192.168.1.0/24", "gpu-box.lan"]}
    assert is_trusted_host("http://192.168.1.50:11434", cfg_trusted["network"]["trusted_hosts"]) is True
    assert is_trusted_host("http://gpu-box.lan:8080/v1", cfg_trusted["network"]["trusted_hosts"]) is True

    oai_trusted = OpenAICompatibleProvider(base_url="http://192.168.1.50:8080/v1", cfg=cfg_trusted)
    assert oai_trusted.is_local is True

    # EgressGate allows trusted host even in offline mode
    gate = EgressGate.from_config(cfg_trusted)
    assert gate.is_online_allowed(purpose="ollama", url="http://gpu-box.lan:11434/api/chat") is True
    assert gate.is_online_allowed(purpose="web", url="https://example.com") is False

    # Data-class routing treats trusted LAN provider as local_only-capable
    engine_trusted = LLMEngine(
        cfg=cfg_trusted,
        provider=oai_trusted,
        settings=SettingsStore(tmp_path / "s1.json"),
    )
    # Must NOT raise DataClassRoutingError (only connection error if unreachable)
    from core.egress import check_data_class_routing

    check_data_class_routing(cfg_trusted, ["memory", "email"], is_local=engine_trusted.is_local)

    # Untrusted remote host must still be refused for local_only data classes
    with pytest.raises(DataClassRoutingError):
        check_data_class_routing(cfg_default, ["memory"], is_local=oai_untrusted.is_local)

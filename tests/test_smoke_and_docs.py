from pathlib import Path
import yaml

from config_loader import DEFAULT_CONFIG, load_config

ROOT = Path(__file__).resolve().parent.parent


def test_core_imports_smoke():
    import confirmation
    import config_loader
    import conversation_store
    import guardrails
    import knowledge_indexer
    import llm_engine
    import llm_provider
    import logging_setup
    import memory_manager
    import ollama_provider
    import orchestrator
    import paths
    import persona
    import policy
    import prompt_builder
    import reminder_manager
    import services
    import settings_store
    import supervisor
    import tool_registry
    import tools

    assert hasattr(orchestrator, "FurinaOrchestrator")


def test_config_yaml_keys_exist_in_defaults():
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    for section, values in raw.items():
        assert section in DEFAULT_CONFIG, f"Section {section} missing from DEFAULT_CONFIG"
        if isinstance(values, dict):
            for key in values:
                assert (
                    key in DEFAULT_CONFIG[section]
                ), f"Key {section}.{key} missing from DEFAULT_CONFIG"
    validated = load_config(str(ROOT / "config.yaml"))
    assert validated["llm"]["provider"] == "ollama"

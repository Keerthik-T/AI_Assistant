import copy
import os

import yaml

DEFAULT_CONFIG = {
    "llm": {
        "model": "gemma4:e2b",
        "temperature": 0.7,
        "max_agent_steps": 3,
    },
    "stt": {
        "model": "tiny.en",
        "device": "cpu",
        "compute_type": "int8",
        "cpu_threads": 4,
        "wake_words": ["hello", "furina", "jarvis"],
        "pause_threshold": 0.8,
        "phrase_time_limit": 12.0,
        "wake_word_timeout": 4.0,
    },
    "tts": {
        "model_path": "kokoro-v1.0.onnx",
        "voices_path": "voices-v1.0.bin",
        "voice": "af_heart:0.65,bf_emma:0.35",
        "speed": 1.08,
        "dynamic_expression": True,
    },
    "memory": {
        "enabled": True,
        "lazy_load": True,
    },
    "ui": {
        "audio_reactive_orb": True,
        "fps": 25,
    },
    "assistant": {
        "location": "Salem, Tamil Nadu",
        "proactive_interval_seconds": 600,
        "enable_morning_briefing": False,
        "enable_proactive_daemon": False,
        "low_ram_gc": True,
    },
    "paths": {
        "memory_db": "memory_db",
        "knowledge_dir": "knowledge",
        "reminders_file": "memory_db/reminders.json",
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(config_path: str = "config.yaml") -> dict:
    """Loads config.yaml merged with safe defaults."""
    if not os.path.isabs(config_path):
        base_dir = os.path.dirname(os.path.abspath(__file__))
        config_path = os.path.join(base_dir, config_path)

    if not os.path.exists(config_path):
        return copy.deepcopy(DEFAULT_CONFIG)

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            user_cfg = yaml.safe_load(f) or {}
        if not isinstance(user_cfg, dict):
            return copy.deepcopy(DEFAULT_CONFIG)
        return _deep_merge(DEFAULT_CONFIG, user_cfg)
    except Exception as e:
        print(f"[Config] Failed to load {config_path}: {e}. Using defaults.")
        return copy.deepcopy(DEFAULT_CONFIG)

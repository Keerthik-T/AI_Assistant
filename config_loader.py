import copy
import logging
import os
from typing import Optional

import yaml

from paths import project_root

logger = logging.getLogger("furinaos")


class ConfigError(ValueError):
    """Raised when config.yaml contains unknown keys or invalid value types."""


DEFAULT_CONFIG = {
    "llm": {
        "provider": "ollama",
        "model": "gemma4:e2b",
        "temperature": 0.7,
        "max_agent_steps": 5,
        "ollama": {
            "host": "",
            "connect_timeout": 3,
            "read_timeout": 120,
            "keep_alive": "10m",
            "num_ctx": 4096,
            "unload_previous_on_switch": False,
        },
        "model_profiles": {
            "gemma4:e2b": {"tool_mode": "auto"},
        },
    },
    "stt": {
        "model": "base.en",
        "device": "cpu",
        "compute_type": "int8",
        "language": "en",
        "wake_words": ["hey furina", "furina", "jarvis"],
        "pause_threshold": 0.8,
        "phrase_time_limit": 15.0,
        "wake_word_timeout": 5.0,
    },
    "tts": {
        "model_path": "kokoro-v1.0.onnx",
        "voices_path": "voices-v1.0.bin",
        "voice": "af_heart:0.65,bf_emma:0.35",
        "speed": 1.08,
        "lang": "en-us",
        "dynamic_expression": True,
    },
    "ui": {
        "audio_reactive_orb": True,
    },
    "assistant": {
        "location": "",
        "proactive_interval_seconds": 300,
        "enable_morning_briefing": False,
        "enable_proactive_daemon": False,
        "quiet_hours": [],
    },
    "network": {
        "mode": "auto",
        "trusted_hosts": [],
    },
    "sandbox": {
        "mode": "strict",
        "backend": "native",
    },
    "routing": {
        "local_only": ["email", "project", "memory"],
        "allow_remote": [],
    },
    "embeddings": {
        "provider": "local_hash",
        "model": "local-hash-384",
    },
    "paths": {
        "memory_db": "memory_db",
        "knowledge_dir": "knowledge",
        "reminders_file": "memory_db/reminders.json",
        "allowed_dirs": [],
    },
    "history": {
        "retain_days": 0,
    },
    "audit": {
        "key_path": "",
    },
}

_CONFIG_CACHE: Optional[dict] = None
_CONFIG_CACHE_PATH: Optional[str] = None


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def validate_config(
    user_cfg: dict, defaults: dict = DEFAULT_CONFIG, prefix: str = ""
) -> None:
    """Validate user config keys and types against defaults."""
    if not isinstance(user_cfg, dict):
        raise ConfigError(f"Config section '{prefix or 'root'}' must be a mapping.")

    for key, value in user_cfg.items():
        full_key = f"{prefix}.{key}" if prefix else str(key)
        if prefix == "llm.model_profiles":
            if not isinstance(value, dict):
                raise ConfigError(
                    f"Config key '{full_key}' must be a mapping, got {type(value).__name__}"
                )
            for pkey, pval in value.items():
                if pkey != "tool_mode":
                    raise ConfigError(f"Unknown config key: '{full_key}.{pkey}'")
                if pval not in ("auto", "native", "json"):
                    raise ConfigError(
                        f"Config key '{full_key}.tool_mode' must be auto|native|json, got {pval!r}"
                    )
            continue
        if key not in defaults:
            if prefix == "llm":
                from providers.registry import get_provider_registry

                spec = get_provider_registry().get(str(key))
                if spec is not None:
                    if not isinstance(value, dict):
                        raise ConfigError(
                            f"Config key '{full_key}' must be a mapping, got {type(value).__name__}"
                        )
                    for secret_k in ("api_key", "secret", "password", "token"):
                        if secret_k in value:
                            raise ConfigError(
                                f"Secrets are not allowed in config.yaml ('{full_key}.{secret_k}'). Use OS keyring or environment variables."
                            )
                    if spec.config_schema:
                        validate_config(value, spec.config_schema, prefix=full_key)
                    continue
            raise ConfigError(f"Unknown config key: '{full_key}'")

        expected = defaults[key]
        if isinstance(expected, dict):
            if not isinstance(value, dict):
                raise ConfigError(
                    f"Config key '{full_key}' must be a mapping, got {type(value).__name__}"
                )
            validate_config(value, expected, prefix=full_key)
        elif isinstance(expected, bool):
            if not isinstance(value, bool):
                raise ConfigError(
                    f"Config key '{full_key}' must be bool, got {type(value).__name__}"
                )
        elif isinstance(expected, int) and not isinstance(expected, bool):
            if not isinstance(value, int) or isinstance(value, bool):
                raise ConfigError(
                    f"Config key '{full_key}' must be int, got {type(value).__name__}"
                )
        elif isinstance(expected, float):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ConfigError(
                    f"Config key '{full_key}' must be float, got {type(value).__name__}"
                )
        elif isinstance(expected, list):
            if not isinstance(value, list):
                raise ConfigError(
                    f"Config key '{full_key}' must be list, got {type(value).__name__}"
                )
        elif isinstance(expected, str):
            if not isinstance(value, str):
                raise ConfigError(
                    f"Config key '{full_key}' must be str, got {type(value).__name__}"
                )


def load_config(config_path: str = "config.yaml") -> dict:
    """Loads config.yaml merged with safe defaults, validating keys and types."""
    if not os.path.isabs(config_path):
        config_path = str(project_root() / config_path)

    if not os.path.exists(config_path):
        return copy.deepcopy(DEFAULT_CONFIG)

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            user_cfg = yaml.safe_load(f) or {}
    except Exception as e:
        logger.error("Failed to parse %s: %s", config_path, e)
        raise ConfigError(f"Failed to parse config file {config_path}: {e}") from e

    try:
        validate_config(user_cfg, DEFAULT_CONFIG)
    except ConfigError as e:
        logger.error("Invalid configuration in %s: %s", config_path, e)
        raise

    return _deep_merge(DEFAULT_CONFIG, user_cfg)


def get_config(config_path: str = "config.yaml", force_reload: bool = False) -> dict:
    """Return cached configuration, loading and validating once."""
    global _CONFIG_CACHE, _CONFIG_CACHE_PATH
    if config_path == "config.yaml":
        env_cfg = os.environ.get("FURINAOS_CONFIG", "").strip()
        if env_cfg:
            config_path = env_cfg
    resolved = (
        config_path
        if os.path.isabs(config_path)
        else str(project_root() / config_path)
    )
    if force_reload or _CONFIG_CACHE is None or _CONFIG_CACHE_PATH != resolved:
        _CONFIG_CACHE = load_config(resolved)
        _CONFIG_CACHE_PATH = resolved
    return _CONFIG_CACHE


def reset_config_cache() -> None:
    """Clear the cached configuration (primarily for tests)."""
    global _CONFIG_CACHE, _CONFIG_CACHE_PATH
    _CONFIG_CACHE = None
    _CONFIG_CACHE_PATH = None

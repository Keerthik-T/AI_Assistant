"""LLM facade managing active provider, model selection, and runtime model switching."""

import logging
import threading
from typing import Any, Optional

from config_loader import get_config
from llm_provider import (
    ChatResult,
    HealthStatus,
    LLMProvider,
    ModelNotFoundError,
)
from ollama_provider import OllamaProvider
from settings_store import SettingsStore

logger = logging.getLogger("furinaos")


class _ExplicitMockProvider(LLMProvider):
    """Explicit demo-mode provider used ONLY when llm.provider == 'mock'."""

    def __init__(self, model: str = "mock-demo") -> None:
        self._model = model

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        options: Optional[dict[str, Any]] = None,
    ) -> ChatResult:
        model = str((options or {}).get("model") or self._model)
        return ChatResult(
            text="DEMO MODE: Mock provider is active. Configure llm.provider: ollama for live responses.",
            tool_calls=[],
            model=model,
            raw_meta={"demo_mode": True},
        )

    def list_models(self) -> list[str]:
        return [self._model]

    def capabilities(self, model: str) -> set[str]:
        return set()

    def health(self) -> HealthStatus:
        return HealthStatus(
            ok=True,
            provider="mock",
            host="local-mock",
            models=[self._model],
        )


class LLMEngine:
    """Facade over LLMProvider with persisted runtime model switching."""

    def __init__(
        self,
        model_name: Optional[str] = None,
        cfg: Optional[dict] = None,
        provider: Optional[LLMProvider] = None,
        settings: Optional[SettingsStore] = None,
    ) -> None:
        full_cfg = cfg or get_config()
        llm_cfg = full_cfg["llm"]
        self._llm_cfg = llm_cfg
        self._lock = threading.Lock()
        self._settings = settings or SettingsStore()
        self._capabilities_cache: dict[str, set[str]] = {}

        saved_model = self._settings.get("model")
        self._current_model = str(
            model_name or saved_model or llm_cfg.get("model", "gemma4:e2b")
        )
        self.temperature = float(llm_cfg.get("temperature", 0.7))
        self.unload_previous_on_switch = bool(
            llm_cfg.get("ollama", {}).get("unload_previous_on_switch", False)
        )

        if provider is not None:
            self.provider = provider
        elif llm_cfg.get("provider", "ollama") == "mock":
            self.provider = _ExplicitMockProvider(self._current_model)
        else:
            ollama_cfg = llm_cfg.get("ollama", {})
            self.provider = OllamaProvider(
                host=ollama_cfg.get("host", ""),
                connect_timeout=ollama_cfg.get("connect_timeout", 3),
                read_timeout=ollama_cfg.get("read_timeout", 120),
                keep_alive=ollama_cfg.get("keep_alive", "10m"),
                num_ctx=ollama_cfg.get("num_ctx", 4096),
                temperature=self.temperature,
                default_model=self._current_model,
            )

    @property
    def current_model(self) -> str:
        with self._lock:
            return self._current_model

    @property
    def model_name(self) -> str:
        return self.current_model

    def list_models(self) -> list[str]:
        return self.provider.list_models()

    def capabilities(self, model: Optional[str] = None) -> set[str]:
        target = model or self.current_model
        with self._lock:
            if target in self._capabilities_cache:
                return set(self._capabilities_cache[target])
        caps = self.provider.capabilities(target)
        with self._lock:
            self._capabilities_cache[target] = set(caps)
        return set(caps)

    def resolve_tool_mode(self, model: Optional[str] = None) -> str:
        """Return 'native' or 'json' for the active/given model."""
        target = model or self.current_model
        profiles = self._llm_cfg.get("model_profiles", {}) or {}
        configured = str(
            (profiles.get(target) or {}).get("tool_mode", "auto")
        ).lower()
        if configured in ("native", "json"):
            return configured
        try:
            caps = self.capabilities(target)
        except Exception:
            return "json"
        return "native" if "tools" in caps else "json"

    def health(self) -> HealthStatus:
        return self.provider.health()

    def set_model(self, name: str) -> str:
        """Validate model against installed models, persist to settings.json, and switch."""
        target = (name or "").strip()
        if not target:
            raise ModelNotFoundError("Model name cannot be empty.")

        installed = self.provider.list_models()
        if target not in installed:
            raise ModelNotFoundError(
                f"Model '{target}' is not installed. Installed models: {installed}. "
                f"Run `ollama pull {target}`."
            )

        with self._lock:
            previous = self._current_model
            self._current_model = target
            self._capabilities_cache.pop(target, None)
            self._settings.set("model", target)

        if (
            self.unload_previous_on_switch
            and previous != target
            and hasattr(self.provider, "unload_model")
        ):
            self.provider.unload_model(previous)

        logger.info("Switched active LLM model from '%s' to '%s'", previous, target)
        return target

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        options: Optional[dict[str, Any]] = None,
    ) -> ChatResult:
        with self._lock:
            active_model = self._current_model
        merged_opts = dict(options or {})
        merged_opts.setdefault("model", active_model)
        merged_opts.setdefault("temperature", self.temperature)
        return self.provider.chat(messages, tools=tools, options=merged_opts)

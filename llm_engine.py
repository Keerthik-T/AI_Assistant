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
from providers.registry import ProviderRegistry, get_provider_registry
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
        registry: Optional[ProviderRegistry] = None,
    ) -> None:
        full_cfg = cfg or get_config()
        self._cfg = full_cfg
        llm_cfg = full_cfg["llm"]
        self._llm_cfg = llm_cfg
        self._lock = threading.Lock()
        self._settings = settings or SettingsStore()
        self._capabilities_cache: dict[str, set[str]] = {}
        self._registry = registry or get_provider_registry()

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
        else:
            provider_id = str(llm_cfg.get("provider", "ollama"))
            merged_llm_cfg = dict(llm_cfg)
            merged_llm_cfg["model"] = self._current_model
            self.provider = self._registry.create(provider_id, merged_llm_cfg)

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

    @property
    def is_local(self) -> bool:
        return bool(getattr(self.provider, "is_local", True))

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        options: Optional[dict[str, Any]] = None,
        data_classes: Optional[list[str]] = None,
    ) -> ChatResult:
        from core.egress import check_data_class_routing

        merged_opts = dict(options or {})
        eff_data_classes = data_classes or merged_opts.pop("data_classes", None)
        check_data_class_routing(
            getattr(self, "_cfg", getattr(self, "cfg", {})),
            eff_data_classes,
            is_local=self.is_local,
        )
        with self._lock:
            active_model = self._current_model
        merged_opts.setdefault("model", active_model)
        merged_opts.setdefault("temperature", self.temperature)
        outbound_messages = messages
        if not self.is_local:
            from guardrails import PIIRedactor

            redactor = PIIRedactor()
            outbound_messages = [
                {
                    **m,
                    "content": redactor.redact(str(m.get("content", "")))["text"]
                    if isinstance(m.get("content"), str)
                    else m.get("content"),
                }
                for m in messages
            ]
        return self.provider.chat(outbound_messages, tools=tools, options=merged_opts)

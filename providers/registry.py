"""Provider plugin registry (ProviderSpec + ProviderRegistry)."""

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from llm_provider import LLMProvider


@dataclass(frozen=True)
class ProviderSpec:
    """Declarative registration entry for an LLM provider plugin."""

    id: str
    factory: Callable[[dict[str, Any], dict[str, Any]], LLMProvider]
    config_schema: dict[str, Any] = field(default_factory=dict)
    capabilities: dict[str, Any] = field(
        default_factory=lambda: {
            "tools": True,
            "vision": False,
            "embeddings": False,
            "ctx_len": 4096,
            "is_local": True,
        }
    )


class ProviderRegistry:
    """Registry mapping provider IDs to ProviderSpecs."""

    def __init__(self) -> None:
        self._specs: dict[str, ProviderSpec] = {}

    def register(self, spec: ProviderSpec, replace: bool = False) -> None:
        pid = spec.id.strip().lower()
        if not pid:
            raise ValueError("Provider id cannot be empty.")
        if pid in self._specs and not replace:
            raise ValueError(f"Provider {pid!r} is already registered.")
        self._specs[pid] = spec

    def get(self, provider_id: str) -> Optional[ProviderSpec]:
        return self._specs.get((provider_id or "").strip().lower())

    def ids(self) -> list[str]:
        return sorted(self._specs.keys())

    def create(
        self,
        provider_id: str,
        llm_cfg: dict[str, Any],
        provider_cfg: Optional[dict[str, Any]] = None,
    ) -> LLMProvider:
        spec = self.get(provider_id)
        if spec is None:
            raise ValueError(
                f"Unknown llm.provider {provider_id!r}. Registered providers: {self.ids()}"
            )
        p_cfg = dict(provider_cfg if provider_cfg is not None else (llm_cfg.get(provider_id) or {}))
        return spec.factory(llm_cfg, p_cfg)


_DEFAULT_REGISTRY = ProviderRegistry()


def _build_ollama_provider(llm_cfg: dict[str, Any], p_cfg: dict[str, Any]) -> LLMProvider:
    from ollama_provider import OllamaProvider

    return OllamaProvider(
        host=str(p_cfg.get("host", "")),
        connect_timeout=float(p_cfg.get("connect_timeout", 3)),
        read_timeout=float(p_cfg.get("read_timeout", 120)),
        keep_alive=str(p_cfg.get("keep_alive", "10m")),
        num_ctx=int(p_cfg.get("num_ctx", 4096)),
        temperature=float(llm_cfg.get("temperature", 0.7)),
        default_model=str(llm_cfg.get("model", "gemma4:e2b")),
    )


def _build_openai_compatible_provider(
    llm_cfg: dict[str, Any], p_cfg: dict[str, Any]
) -> LLMProvider:
    from providers.openai_compatible import OpenAICompatibleProvider

    return OpenAICompatibleProvider(
        base_url=str(p_cfg.get("base_url", "http://127.0.0.1:8080/v1")),
        default_model=str(llm_cfg.get("model", "local-model")),
        timeout=float(p_cfg.get("timeout", 120.0)),
        temperature=float(llm_cfg.get("temperature", 0.7)),
        ctx_len=int(p_cfg.get("ctx_len", 4096)),
        api_key_env=str(p_cfg.get("api_key_env", "FURINAOS_OPENAI_API_KEY")),
        is_local=p_cfg.get("is_local"),
    )


def _build_mock_provider(llm_cfg: dict[str, Any], p_cfg: dict[str, Any]) -> LLMProvider:
    from llm_engine import _ExplicitMockProvider

    return _ExplicitMockProvider(model=str(llm_cfg.get("model", "mock-demo")))


def register_builtin_providers(registry: ProviderRegistry) -> None:
    registry.register(
        ProviderSpec(
            id="ollama",
            factory=_build_ollama_provider,
            config_schema={
                "host": "",
                "connect_timeout": 3,
                "read_timeout": 120,
                "keep_alive": "10m",
                "num_ctx": 4096,
                "unload_previous_on_switch": False,
            },
            capabilities={
                "tools": True,
                "vision": True,
                "embeddings": True,
                "ctx_len": 4096,
                "is_local": True,
            },
        ),
        replace=True,
    )
    registry.register(
        ProviderSpec(
            id="openai_compatible",
            factory=_build_openai_compatible_provider,
            config_schema={
                "base_url": "http://127.0.0.1:8080/v1",
                "timeout": 120.0,
                "ctx_len": 4096,
                "api_key_env": "FURINAOS_OPENAI_API_KEY",
                "is_local": True,
            },
            capabilities={
                "tools": True,
                "vision": False,
                "embeddings": True,
                "ctx_len": 4096,
                "is_local": True,
            },
        ),
        replace=True,
    )
    registry.register(
        ProviderSpec(
            id="mock",
            factory=_build_mock_provider,
            config_schema={},
            capabilities={
                "tools": False,
                "vision": False,
                "embeddings": False,
                "ctx_len": 4096,
                "is_local": True,
            },
        ),
        replace=True,
    )


register_builtin_providers(_DEFAULT_REGISTRY)


def get_provider_registry() -> ProviderRegistry:
    return _DEFAULT_REGISTRY

"""Provider-agnostic LLM contracts and error types."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


class LLMError(RuntimeError):
    """Base error for all LLM provider failures."""


class LLMUnavailableError(LLMError):
    """Raised when the configured LLM backend cannot be reached."""


class ModelNotFoundError(LLMError):
    """Raised when the requested model is not installed on the backend."""


class LLMTimeoutError(LLMError):
    """Raised when the LLM backend request times out."""


class LLMProtocolError(LLMError):
    """Raised when the LLM backend returns a malformed or unexpected response."""


@dataclass
class ChatResult:
    """Normalized response from an LLM chat call."""

    text: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    model: str = ""
    raw_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class HealthStatus:
    """Provider connectivity and installed-model status."""

    ok: bool
    provider: str
    host: str
    models: list[str] = field(default_factory=list)
    error: Optional[str] = None


class LLMProvider(ABC):
    """Abstract interface for LLM backends."""

    @abstractmethod
    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        options: Optional[dict[str, Any]] = None,
    ) -> ChatResult:
        """Send chat messages and return a ChatResult."""

    @abstractmethod
    def list_models(self) -> list[str]:
        """Return installed model names."""

    @abstractmethod
    def capabilities(self, model: str) -> set[str]:
        """Return capability flags (e.g. {'tools', 'vision'}) for a model."""

    @abstractmethod
    def health(self) -> HealthStatus:
        """Check backend reachability and available models."""

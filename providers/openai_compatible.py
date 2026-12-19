"""OpenAI-compatible HTTP provider (llama.cpp server, LM Studio, vLLM, hosted APIs)."""

import json
import os
from typing import Any, Optional
from urllib.parse import urlparse

from providers._http import RequestException, Timeout, build_egress_session

from llm_provider import (
    ChatResult,
    HealthStatus,
    LLMProtocolError,
    LLMProvider,
    LLMTimeoutError,
    LLMUnavailableError,
)


def resolve_provider_secret(provider_id: str, env_var: str = "") -> str:
    """Resolve an API secret from OS keyring (if available) or environment variables."""
    pid = (provider_id or "openai_compatible").strip().lower()
    try:
        import keyring

        val = keyring.get_password("furinaos", f"{pid}_api_key")
        if val:
            return val.strip()
    except Exception:
        pass

    candidates = []
    if env_var:
        candidates.append(env_var)
    candidates.extend(
        [
            f"FURINAOS_{pid.upper()}_API_KEY",
            "FURINAOS_API_KEY",
            "OPENAI_API_KEY",
        ]
    )
    for name in candidates:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return ""


def _is_loopback_url(base_url: str) -> bool:
    host = (urlparse(base_url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")


class OpenAICompatibleProvider(LLMProvider):
    """Provider speaking OpenAI-compatible /v1/chat/completions, /v1/models, /v1/embeddings."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8080/v1",
        default_model: str = "local-model",
        timeout: float = 120.0,
        temperature: float = 0.7,
        ctx_len: int = 4096,
        api_key_env: str = "FURINAOS_OPENAI_API_KEY",
        provider_id: str = "openai_compatible",
        is_local: Optional[bool] = None,
        api_key: Optional[str] = None,
        cfg: Optional[dict[str, Any]] = None,
    ) -> None:
        self.base_url = (base_url or "http://127.0.0.1:8080/v1").rstrip("/")
        self.default_model = default_model
        self.timeout = float(timeout)
        self.temperature = float(temperature)
        self.ctx_len = int(ctx_len)
        self.api_key_env = api_key_env
        self.provider_id = provider_id
        self._explicit_api_key = api_key
        self._cfg = cfg
        if is_local is not None:
            self.is_local = bool(is_local)
        else:
            from core.egress import is_trusted_host

            trusted = ((cfg or {}).get("network") or {}).get("trusted_hosts", [])
            self.is_local = _is_loopback_url(self.base_url) or is_trusted_host(self.base_url, trusted)

    def _session(self):
        return build_egress_session(cfg=self._cfg, purpose="openai_compatible")

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        secret = self._explicit_api_key or resolve_provider_secret(self.provider_id, self.api_key_env)
        if secret:
            headers["Authorization"] = f"Bearer {secret}"
        return headers

    def list_models(self) -> list[str]:
        try:
            resp = self._session().get(
                f"{self.base_url}/models",
                headers=self._headers(),
                timeout=min(10.0, self.timeout),
            )
            resp.raise_for_status()
            data = resp.json()
            return [str(m["id"]) for m in data.get("data", []) if "id" in m]
        except Timeout as e:
            raise LLMTimeoutError(f"Timed out listing models at {self.base_url}") from e
        except RequestException as e:
            raise LLMUnavailableError(f"Provider unreachable at {self.base_url}: {e}") from e

    def capabilities(self, model: str) -> set[str]:
        return {"tools", "embeddings"}

    def capability_info(self, model: str) -> dict[str, Any]:
        return {
            "tools": True,
            "vision": False,
            "embeddings": True,
            "ctx_len": self.ctx_len,
            "is_local": self.is_local,
        }

    def health(self) -> HealthStatus:
        try:
            models = self.list_models()
            return HealthStatus(
                ok=True,
                provider=self.provider_id,
                host=self.base_url,
                models=models,
            )
        except Exception as e:
            return HealthStatus(
                ok=False,
                provider=self.provider_id,
                host=self.base_url,
                models=[],
                error=str(e),
            )

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        options: Optional[dict[str, Any]] = None,
    ) -> ChatResult:
        opts = dict(options or {})
        model = str(opts.get("model") or self.default_model)
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": float(opts.get("temperature", self.temperature)),
        }
        if tools:
            payload["tools"] = tools

        try:
            resp = self._session().post(
                f"{self.base_url}/chat/completions",
                headers=self._headers(),
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except Timeout as e:
            raise LLMTimeoutError(f"Chat timed out at {self.base_url}") from e
        except RequestException as e:
            raise LLMUnavailableError(f"Provider unreachable at {self.base_url}: {e}") from e
        except ValueError as e:
            raise LLMProtocolError(f"Invalid JSON from {self.base_url}: {e}") from e

        choices = data.get("choices") or []
        if not choices:
            raise LLMProtocolError("Empty choices in OpenAI-compatible response.")
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "")
        parsed_calls: list[dict[str, Any]] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments", {})
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except ValueError:
                    pass
            parsed_calls.append({"name": str(fn.get("name", "")), "arguments": raw_args})
        return ChatResult(
            text=text,
            tool_calls=parsed_calls,
            model=str(data.get("model") or model),
            raw_meta=data,
        )

    def embed(self, texts: list[str], model: Optional[str] = None) -> list[list[float]]:
        target = model or self.default_model
        try:
            resp = self._session().post(
                f"{self.base_url}/embeddings",
                headers=self._headers(),
                json={"model": target, "input": texts},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            items = sorted(data.get("data") or [], key=lambda x: x.get("index", 0))
            return [list(map(float, item["embedding"])) for item in items]
        except Timeout as e:
            raise LLMTimeoutError(f"Embeddings timed out at {self.base_url}") from e
        except RequestException as e:
            raise LLMUnavailableError(f"Embeddings unreachable at {self.base_url}: {e}") from e

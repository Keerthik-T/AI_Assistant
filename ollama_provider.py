"""Ollama REST provider using requests (no external Ollama SDK)."""

import json
import os
from typing import Any, Optional
from urllib.parse import urlparse

from providers._http import (
    ConnectTimeout,
    RequestException,
    Timeout,
    build_egress_session,
)

from llm_provider import (
    ChatResult,
    HealthStatus,
    LLMProtocolError,
    LLMProvider,
    LLMTimeoutError,
    LLMUnavailableError,
    ModelNotFoundError,
)


def normalize_ollama_host(host: Optional[str] = None) -> str:
    """Normalize Ollama host into http(s)://host:port, mapping 0.0.0.0 to 127.0.0.1."""
    raw = (host or "").strip()
    if not raw:
        raw = os.environ.get("OLLAMA_HOST", "").strip()
    if not raw:
        return "http://localhost:11434"

    if "://" not in raw:
        raw = f"http://{raw}"

    parsed = urlparse(raw)
    scheme = parsed.scheme or "http"
    hostname = parsed.hostname or "localhost"
    if hostname == "0.0.0.0":
        hostname = "127.0.0.1"
    port = parsed.port or 11434
    return f"{scheme}://{hostname}:{port}"


class OllamaProvider(LLMProvider):
    """Talks directly to Ollama's REST API (/api/tags, /api/show, /api/chat)."""

    def __init__(
        self,
        host: str = "",
        connect_timeout: float = 3.0,
        read_timeout: float = 120.0,
        keep_alive: str = "10m",
        num_ctx: int = 4096,
        temperature: float = 0.7,
        default_model: str = "gemma4:e2b",
        cfg: Optional[dict[str, Any]] = None,
    ) -> None:
        self.base_url = normalize_ollama_host(host)
        self.connect_timeout = float(connect_timeout)
        self.read_timeout = float(read_timeout)
        self.keep_alive = keep_alive
        self.num_ctx = int(num_ctx)
        self.temperature = float(temperature)
        self.default_model = default_model
        self._cfg = cfg
        from core.egress import is_loopback_url, is_trusted_host

        trusted = ((cfg or {}).get("network") or {}).get("trusted_hosts", [])
        self.is_local = is_loopback_url(self.base_url) or is_trusted_host(self.base_url, trusted)

    def _session(self):
        return build_egress_session(cfg=self._cfg, purpose="ollama")

    def _timeout(self) -> tuple[float, float]:
        return (self.connect_timeout, self.read_timeout)

    def _unreachable_error(self, exc: Exception) -> LLMUnavailableError:
        return LLMUnavailableError(
            f"Ollama is not reachable at {self.base_url}. Start it with `ollama serve`."
        )

    def list_models(self) -> list[str]:
        url = f"{self.base_url}/api/tags"
        try:
            resp = self._session().get(url, timeout=self._timeout())
        except ConnectTimeout as e:
            raise self._unreachable_error(e) from e
        except Timeout as e:
            raise LLMTimeoutError(
                f"Timed out listing Ollama models at {self.base_url}."
            ) from e
        except RequestException as e:
            raise self._unreachable_error(e) from e

        if resp.status_code != 200:
            raise LLMProtocolError(
                f"Ollama /api/tags returned HTTP {resp.status_code}: {resp.text[:200]}"
            )
        try:
            data = resp.json()
        except ValueError as e:
            raise LLMProtocolError(f"Invalid JSON from Ollama /api/tags: {e}") from e

        models = data.get("models")
        if not isinstance(models, list):
            raise LLMProtocolError("Ollama /api/tags response missing 'models' list.")
        names = []
        for item in models:
            if isinstance(item, dict) and item.get("name"):
                names.append(str(item["name"]))
        return names

    def capabilities(self, model: str) -> set[str]:
        url = f"{self.base_url}/api/show"
        try:
            resp = self._session().post(
                url, json={"model": model}, timeout=self._timeout()
            )
        except ConnectTimeout as e:
            raise self._unreachable_error(e) from e
        except Timeout as e:
            raise LLMTimeoutError(
                f"Timed out inspecting model '{model}' at {self.base_url}."
            ) from e
        except RequestException as e:
            raise self._unreachable_error(e) from e

        if resp.status_code == 404:
            installed = self._safe_list_models()
            raise ModelNotFoundError(
                f"Model '{model}' is not installed. Installed models: {installed}. "
                f"Run `ollama pull {model}`."
            )
        if resp.status_code != 200:
            raise LLMProtocolError(
                f"Ollama /api/show returned HTTP {resp.status_code}: {resp.text[:200]}"
            )
        try:
            data = resp.json()
        except ValueError as e:
            raise LLMProtocolError(f"Invalid JSON from Ollama /api/show: {e}") from e

        caps = data.get("capabilities")
        if isinstance(caps, list):
            return {str(c).lower() for c in caps}
        return set()

    def _safe_list_models(self) -> list[str]:
        try:
            return self.list_models()
        except Exception:
            return []

    def health(self) -> HealthStatus:
        try:
            models = self.list_models()
            return HealthStatus(
                ok=True,
                provider="ollama",
                host=self.base_url,
                models=models,
            )
        except Exception as e:
            return HealthStatus(
                ok=False,
                provider="ollama",
                host=self.base_url,
                models=[],
                error=str(e),
            )

    def unload_model(self, model: str) -> None:
        """Best-effort unload of a previous model using keep_alive: 0."""
        url = f"{self.base_url}/api/chat"
        try:
            self._session().post(
                url,
                json={"model": model, "messages": [], "stream": False, "keep_alive": 0},
                timeout=self._timeout(),
            )
        except RequestException:
            pass

    @staticmethod
    def _normalize_tool_calls(raw_calls: Any) -> list[dict[str, Any]]:
        if not isinstance(raw_calls, list):
            return []
        normalized = []
        for call in raw_calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            name = fn.get("name")
            if not name:
                continue
            args = fn.get("arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError as e:
                    raise LLMProtocolError(
                        f"Malformed JSON in tool_calls arguments for '{name}': {e}"
                    ) from e
            if args is None:
                args = {}
            normalized.append({"name": str(name), "arguments": args})
        return normalized

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        options: Optional[dict[str, Any]] = None,
    ) -> ChatResult:
        opts = dict(options or {})
        model = str(opts.pop("model", None) or self.default_model)
        stream = bool(opts.pop("stream", False))
        on_chunk = opts.pop("on_chunk", None)
        keep_alive = opts.pop("keep_alive", self.keep_alive)
        req_options = {
            "temperature": float(opts.pop("temperature", self.temperature)),
            "num_ctx": int(opts.pop("num_ctx", self.num_ctx)),
        }
        req_options.update(opts)

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": stream,
            "options": req_options,
            "keep_alive": keep_alive,
        }
        if tools:
            payload["tools"] = tools

        url = f"{self.base_url}/api/chat"
        try:
            resp = self._session().post(
                url, json=payload, timeout=self._timeout(), stream=stream
            )
        except ConnectTimeout as e:
            raise self._unreachable_error(e) from e
        except Timeout as e:
            raise LLMTimeoutError(
                f"Ollama /api/chat timed out for model '{model}'."
            ) from e
        except RequestException as e:
            raise self._unreachable_error(e) from e

        if resp.status_code == 404:
            installed = self._safe_list_models()
            raise ModelNotFoundError(
                f"Model '{model}' not found. Installed models: {installed}. "
                f"Run `ollama pull {model}`."
            )
        if resp.status_code != 200:
            raise LLMProtocolError(
                f"Ollama /api/chat returned HTTP {resp.status_code}: {resp.text[:200]}"
            )

        if stream:
            chunks_text = []
            tool_calls: list[dict[str, Any]] = []
            last_meta: dict[str, Any] = {}
            for line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                if not line:
                    continue
                try:
                    chunk = json.loads(line)
                except ValueError as e:
                    raise LLMProtocolError(
                        f"Malformed NDJSON chunk from Ollama: {e}"
                    ) from e
                msg = chunk.get("message") or {}
                if msg.get("content"):
                    piece = str(msg["content"])
                    chunks_text.append(piece)
                    if on_chunk is not None:
                        on_chunk(piece)
                if msg.get("tool_calls"):
                    tool_calls.extend(self._normalize_tool_calls(msg["tool_calls"]))
                last_meta = chunk
            return ChatResult(
                text="".join(chunks_text),
                tool_calls=tool_calls,
                model=str(last_meta.get("model") or model),
                raw_meta=last_meta,
            )

        try:
            data = resp.json()
        except ValueError as e:
            raise LLMProtocolError(f"Invalid JSON from Ollama /api/chat: {e}") from e

        msg = data.get("message")
        if not isinstance(msg, dict):
            raise LLMProtocolError("Ollama /api/chat response missing 'message' object.")

        text = str(msg.get("content") or "")
        tool_calls = self._normalize_tool_calls(msg.get("tool_calls"))
        return ChatResult(
            text=text,
            tool_calls=tool_calls,
            model=str(data.get("model") or model),
            raw_meta=data,
        )

    def embed(self, texts: list[str], model: Optional[str] = None) -> list[list[float]]:
        target = model or self.default_model
        url = f"{self.base_url}/api/embed"
        try:
            resp = self._session().post(
                url,
                json={"model": target, "input": texts},
                timeout=self._timeout(),
            )
            if resp.status_code == 404:
                # Older Ollama fallback: /api/embeddings (single prompt at a time)
                vectors: list[list[float]] = []
                for text in texts:
                    r2 = self._session().post(
                        f"{self.base_url}/api/embeddings",
                        json={"model": target, "prompt": text},
                        timeout=self._timeout(),
                    )
                    r2.raise_for_status()
                    vectors.append(list(map(float, r2.json().get("embedding", []))))
                return vectors
            resp.raise_for_status()
            data = resp.json()
            return [list(map(float, vec)) for vec in (data.get("embeddings") or [])]
        except Timeout as e:
            raise LLMTimeoutError(f"Ollama embed timed out at {self.base_url}.") from e
        except RequestException as e:
            raise self._unreachable_error(e) from e

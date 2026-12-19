"""Explicit embedding functions (provider-backed or deterministic offline local hash)."""

import hashlib
import math
import re
from typing import Any, Optional

from llm_provider import LLMProvider


class EmbeddingModelMismatchError(ValueError):
    """Raised when a Chroma collection's stored embedding_model_id differs from the active model."""


class LocalHashEmbeddingFunction:
    """Deterministic, zero-network 384-dim feature-hashing embedder for offline mode."""

    def __init__(self, dim: int = 384, model_id: str = "local-hash-384") -> None:
        self.dim = dim
        self.model_id = model_id

    @staticmethod
    def name() -> str:
        return "local-hash-384"

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        norm_text = (text or "").lower().strip()
        if not norm_text:
            return vec
        tokens = re.findall(r"\w+", norm_text)
        features = list(tokens)
        for tok in tokens:
            if len(tok) >= 3:
                for i in range(len(tok) - 2):
                    features.append(tok[i : i + 3])
        if not features:
            features = [norm_text]
        for feat in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            h = int.from_bytes(digest, "little")
            idx = h % self.dim
            sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
            vec[idx] += sign
        mag = math.sqrt(sum(v * v for v in vec))
        if mag > 0.0:
            vec = [v / mag for v in vec]
        return vec

    def __call__(self, input: list[str]) -> list[list[float]]:
        return [self._embed_one(str(t)) for t in input]

    def embed_query(self, input: list[str]) -> list[list[float]]:
        return self(input)


class ProviderEmbeddingFunction:
    """ChromaDB-compatible EmbeddingFunction backed by an LLMProvider.embed()."""

    def __init__(self, provider: LLMProvider, model: str) -> None:
        self.provider = provider
        self.model = model

    def name(self) -> str:
        return f"provider:{self.model}"

    def __call__(self, input: list[str]) -> list[list[float]]:
        return self.provider.embed([str(t) for t in input], model=self.model)

    def embed_query(self, input: list[str]) -> list[list[float]]:
        return self(input)


def build_embedding_function(
    cfg: Optional[dict[str, Any]] = None,
    provider: Optional[LLMProvider] = None,
) -> tuple[str, Any]:
    """Return (embedding_model_id, embedding_function) without downloading external models."""
    emb_cfg = (cfg or {}).get("embeddings") or {}
    emb_provider = str(emb_cfg.get("provider", "local_hash")).strip().lower()
    emb_model = str(emb_cfg.get("model", "local-hash-384")).strip() or "local-hash-384"

    if emb_provider == "auto":
        net_mode = str(((cfg or {}).get("network") or {}).get("mode", "auto")).strip().lower()
        can_use_provider = (
            provider is not None
            and (not hasattr(provider, "is_available") or provider.is_available())
            and (not hasattr(provider, "supports_embeddings") or provider.supports_embeddings())
            and not (net_mode == "offline" and not getattr(provider, "is_local", True))
        )
        if can_use_provider:
            return f"auto:{emb_model}", ProviderEmbeddingFunction(provider, emb_model)
        return "local-hash-384", LocalHashEmbeddingFunction(model_id="local-hash-384")

    if emb_provider != "local_hash" and provider is not None:
        return f"{emb_provider}:{emb_model}", ProviderEmbeddingFunction(provider, emb_model)

    return emb_model, LocalHashEmbeddingFunction(model_id=emb_model)

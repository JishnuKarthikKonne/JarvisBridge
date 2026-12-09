"""Embedding client with Ollama primary and deterministic BoW fallback."""

from __future__ import annotations

import hashlib
import math
import re
import struct
import time
from typing import Any

import httpx

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
DEFAULT_FALLBACK_DIM = 128


def _bow_embedding(text: str, dim: int = DEFAULT_FALLBACK_DIM) -> list[float]:
    """Compute a deterministic L2-normalized hashed bag-of-words vector."""
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return vec
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "little")
        idx = h % dim
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [v / norm for v in vec]
    return vec


def pack_vector(vec: list[float]) -> bytes:
    """Serialize float list as compact little-endian float32 BLOB."""
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes | None) -> list[float]:
    """Deserialize little-endian float32 BLOB back into float list."""
    if not blob:
        return []
    count = len(blob) // 4
    if count == 0 or len(blob) % 4 != 0:
        return []
    return list(struct.unpack(f"<{count}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity safely; returns 0.0 on empty or mismatched dimensions."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


class EmbeddingClient:
    """Generates vector embeddings via Ollama with deterministic local fallback."""

    def __init__(
        self,
        *,
        ollama_base: str = "http://127.0.0.1:11434",
        model: str = "nomic-embed-text",
        timeout_s: float = 0.5,
        allow_ollama: bool = True,
        offline_cooldown_s: float = 30.0,
    ) -> None:
        self.ollama_base = ollama_base.rstrip("/").removesuffix("/v1")
        self.model = model
        self.timeout_s = max(0.1, timeout_s)
        self.allow_ollama = allow_ollama
        self.offline_cooldown_s = max(0.0, offline_cooldown_s)
        self._offline_until: float = 0.0
        self.last_backend: str = "bow_fallback"
        self.ollama_online: bool | None = None

    def embed(self, text: str) -> list[float]:
        """Return embedding vector using Ollama /api/embeddings, falling back to BoW."""
        cleaned = text.strip()
        if not cleaned:
            self.last_backend = "bow_fallback"
            return [0.0] * DEFAULT_FALLBACK_DIM

        now = time.monotonic()
        if self.allow_ollama and now >= self._offline_until:
            try:
                with httpx.Client(timeout=self.timeout_s) as client:
                    resp = client.post(
                        f"{self.ollama_base}/api/embeddings",
                        json={"model": self.model, "prompt": cleaned},
                    )
                    resp.raise_for_status()
                    data: dict[str, Any] = resp.json()
                    raw_vec = data.get("embedding")
                    if isinstance(raw_vec, list) and raw_vec:
                        self.last_backend = "ollama"
                        self.ollama_online = True
                        self._offline_until = 0.0
                        return [float(x) for x in raw_vec]
            except (httpx.HTTPError, ValueError, TypeError):
                self.ollama_online = False
                self._offline_until = now + self.offline_cooldown_s

        self.last_backend = "bow_fallback"
        return _bow_embedding(cleaned)

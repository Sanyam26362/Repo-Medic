"""Embedding provider protocol, offline deterministic provider, and Gemini REST provider."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Protocol

import httpx

from repomedic.modules.indexing.ast_parser import ExtractedChunk
from repomedic.modules.indexing.models import EMBEDDING_DIMENSIONS

_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"([A-Z]+)([A-Z][a-z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_DEFAULT_MAX_EMBEDDING_TEXT_CHARS: int = 8_000
_GEMINI_API_BASE: str = "https://generativelanguage.googleapis.com/v1beta/models"


class EmbeddingTaskType(StrEnum):
    """Gemini embedding task type hint."""

    RETRIEVAL_DOCUMENT = "RETRIEVAL_DOCUMENT"
    RETRIEVAL_QUERY = "RETRIEVAL_QUERY"


class EmbeddingError(Exception):
    """Raised when embedding generation fails due to transport, API, or shape errors."""


class EmbeddingProvider(Protocol):
    """Typed interface implemented by all embedding providers."""

    @property
    def model_name(self) -> str:
        """Stable model identifier persisted on every `code_chunks` row."""
        ...

    @property
    def dimensions(self) -> int:
        """Output vector dimensionality."""
        ...

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: EmbeddingTaskType = EmbeddingTaskType.RETRIEVAL_DOCUMENT,
    ) -> list[list[float]]:
        """Embed a batch of strings into L2-normalized vectors."""
        ...


def _unit_basis_vector(dimensions: int) -> list[float]:
    vec = [0.0] * dimensions
    vec[0] = 1.0
    return vec


def _l2_normalize(values: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0.0 or not math.isfinite(norm):
        return _unit_basis_vector(len(values))
    return [v / norm for v in values]


def _tokenize_code(text: str) -> list[str]:
    split_camel = _CAMEL_BOUNDARY_1.sub(r"\1 \2", text)
    split_camel = _CAMEL_BOUNDARY_2.sub(r"\1 \2", split_camel)
    return _TOKEN_RE.findall(split_camel.lower())


def build_chunk_embedding_text(
    chunk: ExtractedChunk,
    *,
    max_chars: int = _DEFAULT_MAX_EMBEDDING_TEXT_CHARS,
) -> str:
    """Build bounded text combining chunk path, kind, qualified name, and content."""
    header_parts = [f"file: {chunk.file_path}", f"kind: {chunk.chunk_kind.value}"]
    if chunk.qualified_name:
        header_parts.append(f"symbol: {chunk.qualified_name}")
    header = "\n".join(header_parts)
    combined = f"{header}\n\n{chunk.content}"
    return combined[:max_chars] if len(combined) > max_chars else combined


class HashEmbeddingProvider:
    """Deterministic offline 768-dim L2-normalized token-hashing embedding provider."""

    def __init__(
        self,
        *,
        model_name: str = "hash-embedding-v1",
        dimensions: int = EMBEDDING_DIMENSIONS,
    ) -> None:
        if dimensions <= 0:
            raise ValueError("dimensions must be positive")
        self._model_name = model_name
        self._dimensions = dimensions

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def _embed_one(self, text: str) -> list[float]:
        tokens = _tokenize_code(text)
        if not tokens:
            return _unit_basis_vector(self._dimensions)

        buckets = [0.0] * self._dimensions
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:4], "big") % self._dimensions
            sign = 1.0 if (digest[4] & 1) == 0 else -1.0
            buckets[bucket] += sign
        return _l2_normalize(buckets)

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: EmbeddingTaskType = EmbeddingTaskType.RETRIEVAL_DOCUMENT,
    ) -> list[list[float]]:
        _ = task_type
        return [self._embed_one(text) for text in texts]


class GeminiEmbeddingProvider:
    """Gemini REST `batchEmbedContents` provider pinned to 768-dim vectors (ADR-0002)."""

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = "gemini-embedding-001",
        dimensions: int = EMBEDDING_DIMENSIONS,
        batch_size: int = 100,
        max_retries: int = 3,
        base_backoff_seconds: float = 0.5,
        timeout_seconds: float = 30.0,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("api_key must be non-empty")
        if dimensions <= 0:
            raise ValueError("dimensions must be positive")
        if batch_size <= 0:
            raise ValueError("batch_size must be positive")

        self._api_key = cleaned_key
        self._model_name = model_name.removeprefix("models/")
        self._dimensions = dimensions
        self._batch_size = batch_size
        self._max_retries = max_retries
        self._base_backoff_seconds = base_backoff_seconds
        self._timeout_seconds = timeout_seconds
        self._http_client = http_client
        self._transport = transport

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    def _sanitize(self, text: str) -> str:
        return text.replace(self._api_key, "[REDACTED]")

    def _parse_batch_response(
        self,
        data: object,
        expected_count: int,
    ) -> list[list[float]]:
        if not isinstance(data, dict):
            raise EmbeddingError("Gemini embedding response payload is not a JSON object")
        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list):
            raise EmbeddingError("Gemini embedding response missing 'embeddings' list")
        if len(embeddings) != expected_count:
            raise EmbeddingError(
                f"Gemini embedding count mismatch: expected {expected_count}, "
                f"got {len(embeddings)}"
            )

        vectors: list[list[float]] = []
        for idx, item in enumerate(embeddings):
            if not isinstance(item, dict):
                raise EmbeddingError(f"Embedding entry {idx} is not an object")
            raw_values = item.get("values")
            if not isinstance(raw_values, list):
                raise EmbeddingError(f"Embedding entry {idx} missing 'values' list")
            if len(raw_values) != self._dimensions:
                raise EmbeddingError(
                    f"Embedding dimension mismatch at index {idx}: "
                    f"expected {self._dimensions}, got {len(raw_values)}"
                )
            floats: list[float] = []
            for val in raw_values:
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    raise EmbeddingError(f"Embedding entry {idx} contains non-numeric value")
                fval = float(val)
                if not math.isfinite(fval):
                    raise EmbeddingError(f"Embedding entry {idx} contains non-finite value")
                floats.append(fval)
            vectors.append(_l2_normalize(floats))
        return vectors

    async def _embed_batch(
        self,
        client: httpx.AsyncClient,
        batch: Sequence[str],
        task_type: EmbeddingTaskType,
    ) -> list[list[float]]:
        url = f"{_GEMINI_API_BASE}/{self._model_name}:batchEmbedContents"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "requests": [
                {
                    "model": f"models/{self._model_name}",
                    "content": {"parts": [{"text": text}]},
                    "taskType": task_type.value,
                    "outputDimensionality": self._dimensions,
                }
                for text in batch
            ]
        }

        last_error: str = "unknown error"
        for attempt in range(self._max_retries + 1):
            try:
                response = await client.post(url, headers=headers, json=payload)
            except httpx.TransportError as exc:
                last_error = self._sanitize(f"{type(exc).__name__}: {exc}")
                if attempt < self._max_retries:
                    delay = self._base_backoff_seconds * (2**attempt)
                    await asyncio.sleep(delay)
                    continue
                raise EmbeddingError(
                    f"Gemini embedding transport failed after {attempt + 1} attempts: {last_error}"
                ) from None

            if response.status_code == 200:
                try:
                    data: object = response.json()
                except ValueError as exc:
                    raise EmbeddingError(
                        f"Gemini embedding returned invalid JSON: {self._sanitize(str(exc))}"
                    ) from None
                return self._parse_batch_response(data, expected_count=len(batch))

            body_preview = self._sanitize(response.text[:300])
            last_error = f"HTTP {response.status_code}: {body_preview}"
            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = self._base_backoff_seconds * (2**attempt)
                await asyncio.sleep(delay)
                continue

            raise EmbeddingError(f"Gemini embedding request failed: {last_error}")

        raise EmbeddingError(f"Gemini embedding request failed: {last_error}")

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        task_type: EmbeddingTaskType = EmbeddingTaskType.RETRIEVAL_DOCUMENT,
    ) -> list[list[float]]:
        if not texts:
            return []

        results: list[list[float]] = []
        if self._http_client is not None:
            for start in range(0, len(texts), self._batch_size):
                batch = texts[start : start + self._batch_size]
                results.extend(await self._embed_batch(self._http_client, batch, task_type))
            return results

        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=self._timeout_seconds,
        ) as client:
            for start in range(0, len(texts), self._batch_size):
                batch = texts[start : start + self._batch_size]
                results.extend(await self._embed_batch(client, batch, task_type))
        return results

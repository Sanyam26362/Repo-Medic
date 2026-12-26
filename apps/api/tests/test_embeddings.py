"""Offline unit tests for HashEmbeddingProvider and GeminiEmbeddingProvider."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence

import httpx
import pytest

from repomedic.modules.indexing import (
    EMBEDDING_DIMENSIONS,
    ChunkKind,
    EmbeddingError,
    EmbeddingTaskType,
    ExtractedChunk,
    GeminiEmbeddingProvider,
    HashEmbeddingProvider,
    build_chunk_embedding_text,
)

FAKE_API_KEY = "super-secret-gemini-test-key-xyz"


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _l2_norm(vec: Sequence[float]) -> float:
    return math.sqrt(sum(v * v for v in vec))


def _make_raw_vector(seed: float, dims: int = EMBEDDING_DIMENSIONS) -> list[float]:
    return [seed + float((i % 7) + 1) * 0.1 for i in range(dims)]


async def test_hash_embedding_provider_deterministic_normalized_and_similarity() -> None:
    provider = HashEmbeddingProvider()
    assert provider.model_name == "hash-embedding-v1"
    assert provider.dimensions == EMBEDDING_DIMENSIONS

    texts = [
        "def parse_invoice_total(invoice_items): return sum(invoice_items)",
        "def computeInvoiceTotal(invoice_items): return sum(invoice_items)",
        "class SocketConnectionPool: def establish_handshake(self): pass",
        "",
    ]
    first = await provider.embed_texts(texts)
    second = await provider.embed_texts(texts)
    assert first == second
    assert len(first) == 4
    for vec in first:
        assert len(vec) == EMBEDDING_DIMENSIONS
        assert math.isclose(_l2_norm(vec), 1.0, abs_tol=1e-6)

    # Empty string falls back to unit basis vector [1.0, 0.0, ...]
    assert first[3][0] == 1.0
    assert all(v == 0.0 for v in first[3][1:])

    sim_related = _cosine_similarity(first[0], first[1])
    sim_unrelated = _cosine_similarity(first[0], first[2])
    assert sim_related > sim_unrelated


def test_build_chunk_embedding_text_includes_metadata_and_bounds_length() -> None:
    chunk = ExtractedChunk(
        file_path="src/billing.py",
        chunk_kind=ChunkKind.FUNCTION,
        symbol_name="parse_invoice",
        qualified_name="src.billing.parse_invoice",
        start_line=1,
        end_line=2,
        content="def parse_invoice():\n    return " + ("x" * 100),
        content_sha256="a" * 64,
    )
    full = build_chunk_embedding_text(chunk)
    assert "file: src/billing.py" in full
    assert "kind: function" in full
    assert "symbol: src.billing.parse_invoice" in full
    assert "def parse_invoice():" in full

    bounded = build_chunk_embedding_text(chunk, max_chars=50)
    assert len(bounded) == 50


async def test_gemini_embedding_provider_headers_payload_batching_and_normalization() -> None:
    captured_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        assert request.url.host == "generativelanguage.googleapis.com"
        assert request.url.path == "/v1beta/models/gemini-embedding-001:batchEmbedContents"
        assert not request.url.query
        assert FAKE_API_KEY not in str(request.url)
        assert request.headers["x-goog-api-key"] == FAKE_API_KEY

        body = json.loads(request.content.decode("utf-8"))
        reqs = body["requests"]
        for req in reqs:
            assert req["model"] == "models/gemini-embedding-001"
            assert req["outputDimensionality"] == EMBEDDING_DIMENSIONS
            assert req["taskType"] == EmbeddingTaskType.RETRIEVAL_QUERY.value

        embeddings = [{"values": _make_raw_vector(float(i + 1))} for i in range(len(reqs))]
        return httpx.Response(200, json={"embeddings": embeddings})

    transport = httpx.MockTransport(handler)
    provider = GeminiEmbeddingProvider(
        api_key=FAKE_API_KEY,
        batch_size=2,
        transport=transport,
    )
    vectors = await provider.embed_texts(
        ["one", "two", "three", "four", "five"],
        task_type=EmbeddingTaskType.RETRIEVAL_QUERY,
    )
    assert len(captured_requests) == 3
    assert len(vectors) == 5
    for vec in vectors:
        assert len(vec) == EMBEDDING_DIMENSIONS
        assert math.isclose(_l2_norm(vec), 1.0, abs_tol=1e-6)


@pytest.mark.parametrize("transient_status", [429, 503])
async def test_gemini_embedding_provider_retries_transient_errors(transient_status: int) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(transient_status, text="temporary overload")
        return httpx.Response(
            200,
            json={"embeddings": [{"values": _make_raw_vector(1.0)}]},
        )

    provider = GeminiEmbeddingProvider(
        api_key=FAKE_API_KEY,
        max_retries=2,
        base_backoff_seconds=0.001,
        transport=httpx.MockTransport(handler),
    )
    vectors = await provider.embed_texts(["hello"])
    assert attempts == 2
    assert len(vectors) == 1
    assert len(vectors[0]) == EMBEDDING_DIMENSIONS


@pytest.mark.parametrize("fatal_status", [400, 401])
async def test_gemini_embedding_provider_fails_fast_without_leaking_key(fatal_status: int) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(fatal_status, text=f"Invalid key: {FAKE_API_KEY}")

    provider = GeminiEmbeddingProvider(
        api_key=FAKE_API_KEY,
        max_retries=3,
        base_backoff_seconds=0.001,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(EmbeddingError) as exc_info:
        await provider.embed_texts(["hello"])

    assert attempts == 1
    assert FAKE_API_KEY not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


async def test_gemini_embedding_provider_rejects_wrong_dimension() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [{"values": [0.1] * 10}]})

    provider = GeminiEmbeddingProvider(
        api_key=FAKE_API_KEY,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(EmbeddingError, match="dimension mismatch"):
        await provider.embed_texts(["hello"])


async def test_gemini_embedding_provider_rejects_mismatched_count() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"embeddings": [{"values": _make_raw_vector(1.0)}]},
        )

    provider = GeminiEmbeddingProvider(
        api_key=FAKE_API_KEY,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(EmbeddingError, match="count mismatch"):
        await provider.embed_texts(["one", "two"])

"""Offline unit tests for Phase 3.2 LLMProvider abstraction, Gemini/Grok & cost accounting."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from repomedic.core.config import AppSettings, SandboxSettings
from repomedic.modules.agent import (
    DEFAULT_MODEL_PRICING,
    FALLBACK_MODEL_PRICING,
    CostLedger,
    FakeLLMProvider,
    FallbackLLMProvider,
    GeminiLLMProvider,
    GrokLLMProvider,
    LLMConfigurationError,
    LLMMessage,
    LLMProviderError,
    LLMResponse,
    LLMResponseParseError,
    LLMToolCall,
    LLMUsage,
    ModelPricing,
    ToolName,
    ToolRegistry,
    build_llm_provider,
    calculate_cost_usd,
    lookup_model_pricing,
    sanitize_schema_for_gemini,
)

GEMINI_KEY = "AIzaSyTEST-GEMINI-SECRET-KEY-999"
XAI_KEY = "xai-TEST-GROK-SECRET-KEY-888"


class _SampleDecision(BaseModel):
    root_cause: str
    confidence: float


def _collect_keys(node: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            keys.add(str(k))
            keys.update(_collect_keys(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_collect_keys(item))
    return keys


# ---------------------------------------------------------------------------
# Pricing & CostLedger
# ---------------------------------------------------------------------------


def test_pricing_lookup_cost_math_quantization_and_fallback() -> None:
    assert lookup_model_pricing("models/GEMINI-2.5-FLASH") == DEFAULT_MODEL_PRICING[
        "gemini-2.5-flash"
    ]
    assert lookup_model_pricing("grok-3-mini") == DEFAULT_MODEL_PRICING["grok-3-mini"]

    # Exact Decimal math: gemini-2.5-pro ($1.25 / 1M in, $10.00 / 1M out)
    # 12_000 in -> 0.0150; 3_456 out -> 0.03456; sum -> 0.04956 -> rounded HALF_UP to 0.0496
    cost = calculate_cost_usd(
        model_name="gemini-2.5-pro",
        input_tokens=12_000,
        output_tokens=3_456,
    )
    assert cost == Decimal("0.0496")

    # grok-3-mini ($0.30 / 1M in, $0.50 / 1M out): 100_000 in -> 0.0300, 20_000 out -> 0.0100
    grok_cost = calculate_cost_usd(
        model_name="grok-3-mini",
        input_tokens=100_000,
        output_tokens=20_000,
    )
    assert grok_cost == Decimal("0.0400")

    # Unknown model uses conservative non-zero fallback pricing (never silently $0.0000).
    unknown_pricing = lookup_model_pricing("mystery-future-model-v9")
    assert unknown_pricing == FALLBACK_MODEL_PRICING
    unknown_cost = calculate_cost_usd(
        model_name="mystery-future-model-v9",
        input_tokens=10_000,
        output_tokens=10_000,
    )
    assert unknown_cost > Decimal("0.0000")
    assert unknown_cost == Decimal("0.2000")

    # Override pricing works cleanly.
    custom = ModelPricing(input_per_1m_usd=Decimal("1.00"), output_per_1m_usd=Decimal("2.00"))
    assert lookup_model_pricing("models/custom-x", overrides={"custom-x": custom}) == custom

    # Negative / bool token counts rejected.
    with pytest.raises(ValueError, match="input_tokens"):
        calculate_cost_usd(model_name="gemini-2.5-flash", input_tokens=-1, output_tokens=10)
    with pytest.raises(ValueError, match="output_tokens"):
        calculate_cost_usd(model_name="gemini-2.5-flash", input_tokens=10, output_tokens=-5)
    with pytest.raises(ValueError, match="input_tokens"):
        calculate_cost_usd(model_name="gemini-2.5-flash", input_tokens=True, output_tokens=10)


def test_cost_ledger_accumulates_totals_accurately() -> None:
    ledger = CostLedger()
    ledger.record(
        provider="gemini",
        model="gemini-2.5-flash",
        input_tokens=1_000,
        output_tokens=200,
        cost_usd=Decimal("0.0008"),
    )
    ledger.record(
        provider="grok",
        model="grok-3-mini",
        input_tokens=500,
        output_tokens=100,
        cost_usd=Decimal("0.0002"),
        fallback_used=True,
    )
    assert len(ledger.entries) == 2
    assert ledger.entries[1].fallback_used is True
    assert ledger.total_input_tokens == 1_500
    assert ledger.total_output_tokens == 300
    assert ledger.total_tokens == 1_800
    assert ledger.total_cost_usd == Decimal("0.0010")

    with pytest.raises(ValueError, match="cost_usd"):
        ledger.record(
            provider="gemini",
            model="gemini-2.5-flash",
            input_tokens=1,
            output_tokens=1,
            cost_usd=Decimal("-0.0001"),
        )


# ---------------------------------------------------------------------------
# Gemini JSON Schema Sanitizer
# ---------------------------------------------------------------------------


def test_sanitize_schema_for_gemini_cleans_real_search_code_tool_definition() -> None:
    registry = ToolRegistry()
    search_def = next(d for d in registry.list_tool_definitions() if d.name == ToolName.SEARCH_CODE)
    sanitized = sanitize_schema_for_gemini(search_def.input_schema)
    all_keys = _collect_keys(sanitized)

    assert "$defs" not in all_keys
    assert "$ref" not in all_keys
    assert "additionalProperties" not in all_keys
    assert "anyOf" not in all_keys
    assert "title" not in all_keys
    assert "default" not in all_keys

    # Dereferenced RetrievalMode enum and collapsed nullable path_prefix preserved.
    props = sanitized["properties"]
    assert props["mode"]["enum"] == ["vector", "lexical", "hybrid"]
    assert props["path_prefix"]["type"] == "string"
    assert props["path_prefix"]["nullable"] is True


# ---------------------------------------------------------------------------
# GeminiLLMProvider
# ---------------------------------------------------------------------------


async def test_gemini_provider_positive_text_tool_call_and_structured_schema() -> None:
    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        assert request.headers["x-goog-api-key"] == GEMINI_KEY
        assert GEMINI_KEY not in str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        assert body["systemInstruction"]["parts"][0]["text"] == "You are RepoMedic."
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        assert "responseSchema" in body["generationConfig"]
        func_decls = body["tools"][0]["functionDeclarations"]
        assert len(func_decls) == 1
        assert func_decls[0]["name"] == "search_code"
        assert "$defs" not in _collect_keys(func_decls[0]["parameters"])

        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "Searching repository."},
                                {
                                    "functionCall": {
                                        "id": "call-1",
                                        "name": "search_code",
                                        "args": {"query": "discount"},
                                    }
                                },
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 10_000,
                    "candidatesTokenCount": 2_000,
                    "totalTokenCount": 12_000,
                },
            },
        )

    registry = ToolRegistry()
    search_def = next(d for d in registry.list_tool_definitions() if d.name == ToolName.SEARCH_CODE)
    provider = GeminiLLMProvider(
        api_key=GEMINI_KEY,
        model_name="gemini-2.5-flash",
        transport=httpx.MockTransport(_handler),
        base_backoff_seconds=0.0,
    )
    assert GEMINI_KEY not in repr(provider)

    resp = await provider.complete(
        messages=[
            LLMMessage(role="system", content="You are RepoMedic."),
            LLMMessage(role="user", content="Find discount logic"),
            LLMMessage(
                role="assistant",
                content="",
                tool_calls=(LLMToolCall(id="prev-1", name="get_symbol", arguments={"x": 1}),),
            ),
            LLMMessage(role="tool", tool_call_id="prev-1", tool_name="get_symbol", content="{}"),
        ],
        tools=[search_def],
        response_schema=_SampleDecision,
    )
    assert len(captured) == 1
    assert resp.provider == "gemini"
    assert resp.model == "gemini-2.5-flash"
    assert resp.content == "Searching repository."
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0] == LLMToolCall(
        id="call-1",
        name="search_code",
        arguments={"query": "discount"},
    )
    assert resp.usage.input_tokens == 10_000
    assert resp.usage.output_tokens == 2_000
    assert resp.usage.total_tokens == 12_000
    # 10k * 0.30/1M + 2k * 2.50/1M = 0.003 + 0.005 = 0.0080
    assert resp.usage.cost_usd == Decimal("0.0080")
    assert resp.fallback_used is False


async def test_gemini_retries_transient_errors_and_succeeds() -> None:
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        _ = request
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, text="rate limited")
        if attempts == 2:
            raise httpx.ConnectError("transient network drop")
        if attempts == 3:
            return httpx.Response(503, text="service unavailable")
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "recovered"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50},
            },
        )

    provider = GeminiLLMProvider(
        api_key=GEMINI_KEY,
        model_name="gemini-2.5-flash",
        max_retries=3,
        base_backoff_seconds=0.0,
        transport=httpx.MockTransport(_handler),
    )
    resp = await provider.complete(messages=[LLMMessage(role="user", content="hi")])
    assert attempts == 4
    assert resp.content == "recovered"
    assert resp.usage.total_tokens == 150


@pytest.mark.parametrize("status_code", [400, 401])
async def test_gemini_fails_fast_and_redacts_key(status_code: int) -> None:
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        _ = request
        attempts += 1
        return httpx.Response(status_code, text=f"bad key {GEMINI_KEY}")

    provider = GeminiLLMProvider(
        api_key=GEMINI_KEY,
        max_retries=3,
        base_backoff_seconds=0.0,
        transport=httpx.MockTransport(_handler),
    )
    with pytest.raises(LLMProviderError) as exc_info:
        await provider.complete(messages=[LLMMessage(role="user", content="hi")])

    assert attempts == 1
    assert GEMINI_KEY not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


async def test_gemini_parse_errors_and_transport_key_redaction() -> None:
    def _bad_json(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, content=b"{not-json")

    def _no_candidates(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200, json={"candidates": []})

    def _secret_transport_err(request: httpx.Request) -> httpx.Response:
        _ = request
        raise httpx.ConnectError(f"failed with {GEMINI_KEY}")

    p1 = GeminiLLMProvider(api_key=GEMINI_KEY, transport=httpx.MockTransport(_bad_json))
    with pytest.raises(LLMResponseParseError):
        await p1.complete(messages=[LLMMessage(role="user", content="hi")])

    p2 = GeminiLLMProvider(api_key=GEMINI_KEY, transport=httpx.MockTransport(_no_candidates))
    with pytest.raises(LLMResponseParseError):
        await p2.complete(messages=[LLMMessage(role="user", content="hi")])

    p3 = GeminiLLMProvider(
        api_key=GEMINI_KEY,
        max_retries=0,
        transport=httpx.MockTransport(_secret_transport_err),
    )
    with pytest.raises(LLMProviderError) as exc_info:
        await p3.complete(messages=[LLMMessage(role="user", content="hi")])
    assert GEMINI_KEY not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


# ---------------------------------------------------------------------------
# GrokLLMProvider
# ---------------------------------------------------------------------------


async def test_grok_provider_positive_text_tool_call_and_structured_schema() -> None:
    captured: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        assert request.headers["authorization"] == f"Bearer {XAI_KEY}"
        assert str(request.url) == "https://api.x.ai/v1/chat/completions"
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "grok-3-mini"
        assert body["tools"][0]["type"] == "function"
        assert body["tools"][0]["function"]["name"] == "search_code"
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["strict"] is True

        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "Checking files.",
                            "tool_calls": [
                                {
                                    "id": "xai-call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "search_code",
                                        "arguments": '{"query": "tax"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {
                    "prompt_tokens": 100_000,
                    "completion_tokens": 20_000,
                    "total_tokens": 120_000,
                },
            },
        )

    registry = ToolRegistry()
    search_def = next(d for d in registry.list_tool_definitions() if d.name == ToolName.SEARCH_CODE)
    provider = GrokLLMProvider(
        api_key=XAI_KEY,
        model_name="grok-3-mini",
        transport=httpx.MockTransport(_handler),
        base_backoff_seconds=0.0,
    )
    assert XAI_KEY not in repr(provider)

    resp = await provider.complete(
        messages=[
            LLMMessage(role="system", content="System"),
            LLMMessage(role="user", content="Find tax"),
            LLMMessage(
                role="assistant",
                content="",
                tool_calls=(LLMToolCall(id="old-1", name="get_file", arguments={"p": "a.py"}),),
            ),
            LLMMessage(role="tool", tool_call_id="old-1", tool_name="get_file", content="ok"),
        ],
        tools=[search_def],
        response_schema=_SampleDecision,
    )
    assert len(captured) == 1
    assert resp.provider == "grok"
    assert resp.model == "grok-3-mini"
    assert resp.content == "Checking files."
    assert resp.tool_calls == (
        LLMToolCall(id="xai-call-1", name="search_code", arguments={"query": "tax"}),
    )
    assert resp.usage.cost_usd == Decimal("0.0400")
    assert resp.finish_reason == "tool_calls"


async def test_grok_retries_fail_fast_redaction_and_invalid_tool_args() -> None:
    attempts = 0

    def _retry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        _ = request
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, text="slow down")
        if attempts == 2:
            return httpx.Response(502, text="bad gateway")
        if attempts == 3:
            raise httpx.ReadTimeout("timed out")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    p_retry = GrokLLMProvider(
        api_key=XAI_KEY,
        max_retries=3,
        base_backoff_seconds=0.0,
        transport=httpx.MockTransport(_retry_handler),
    )
    resp = await p_retry.complete(messages=[LLMMessage(role="user", content="ping")])
    assert attempts == 4
    assert resp.content == "ok"

    # Fail fast on 401 and redact key.
    auth_attempts = 0

    def _auth_fail(request: httpx.Request) -> httpx.Response:
        nonlocal auth_attempts
        _ = request
        auth_attempts += 1
        return httpx.Response(401, text=f"unauthorized {XAI_KEY}")

    p_auth = GrokLLMProvider(
        api_key=XAI_KEY,
        max_retries=3,
        base_backoff_seconds=0.0,
        transport=httpx.MockTransport(_auth_fail),
    )
    with pytest.raises(LLMProviderError) as exc_info:
        await p_auth.complete(messages=[LLMMessage(role="user", content="ping")])
    assert auth_attempts == 1
    assert XAI_KEY not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)

    # Non-JSON / non-object tool arguments rejected.
    for bad_args in ("[1,2]", "{bad"):

        def _bad_tool_args(request: httpx.Request, payload: str = bad_args) -> httpx.Response:
            _ = request
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {"name": "search_code", "arguments": payload},
                                    }
                                ],
                            }
                        }
                    ]
                },
            )

        p_bad = GrokLLMProvider(api_key=XAI_KEY, transport=httpx.MockTransport(_bad_tool_args))
        with pytest.raises(LLMResponseParseError):
            await p_bad.complete(messages=[LLMMessage(role="user", content="ping")])


# ---------------------------------------------------------------------------
# FallbackLLMProvider, FakeLLMProvider & build_llm_provider
# ---------------------------------------------------------------------------


def _sample_response(provider: str, model: str, cost: str) -> LLMResponse:
    return LLMResponse(
        provider=provider,
        model=model,
        content=f"from-{provider}",
        usage=LLMUsage(
            input_tokens=100,
            output_tokens=25,
            total_tokens=125,
            cost_usd=Decimal(cost),
        ),
        finish_reason="stop",
        latency_ms=5,
    )


async def test_fallback_provider_routing_and_error_handling() -> None:
    # Primary succeeds -> fallback untouched.
    primary_ok = FakeLLMProvider([_sample_response("gemini", "gemini-2.5-flash", "0.0010")])
    fallback_unused = FakeLLMProvider([_sample_response("grok", "grok-3-mini", "0.0020")])
    combo_ok = FallbackLLMProvider(primary=primary_ok, fallback=fallback_unused)
    res_ok = await combo_ok.complete(messages=[LLMMessage(role="user", content="hello")])
    assert res_ok.provider == "gemini"
    assert res_ok.fallback_used is False
    assert len(primary_ok.requests) == 1
    assert len(fallback_unused.requests) == 0

    # Primary fails with LLMProviderError -> falls back cleanly with fallback_used=True.
    primary_down = FakeLLMProvider([LLMProviderError("Gemini 503 outage")])
    fallback_ok = FakeLLMProvider([_sample_response("grok", "grok-3-mini", "0.0025")])
    combo_fb = FallbackLLMProvider(primary=primary_down, fallback=fallback_ok)
    res_fb = await combo_fb.complete(messages=[LLMMessage(role="user", content="hello")])
    assert res_fb.provider == "grok"
    assert res_fb.fallback_used is True
    assert res_fb.usage.cost_usd == Decimal("0.0025")

    # Both fail -> raises LLMProviderError mentioning both failures and no leaked keys.
    p_fail = FakeLLMProvider([LLMProviderError("primary [REDACTED] error")])
    f_fail = FakeLLMProvider([LLMProviderError("fallback [REDACTED] error")])
    combo_both = FallbackLLMProvider(primary=p_fail, fallback=f_fail)
    with pytest.raises(LLMProviderError) as exc_info:
        await combo_both.complete(messages=[LLMMessage(role="user", content="hello")])
    msg = str(exc_info.value)
    assert "primary" in msg.lower()
    assert "fallback" in msg.lower()
    assert GEMINI_KEY not in msg
    assert XAI_KEY not in msg

    # Empty messages raises ValueError before calling either provider.
    p_empty = FakeLLMProvider([])
    f_empty = FakeLLMProvider([])
    combo_empty = FallbackLLMProvider(primary=p_empty, fallback=f_empty)
    with pytest.raises(ValueError, match="messages"):
        await combo_empty.complete(messages=[])
    assert len(p_empty.requests) == 0
    assert len(f_empty.requests) == 0


def test_build_llm_provider_and_sandbox_settings_isolation() -> None:
    both = AppSettings(gemini_api_key=GEMINI_KEY, xai_api_key=XAI_KEY)
    assert isinstance(build_llm_provider(both), FallbackLLMProvider)

    only_gemini = AppSettings(gemini_api_key=GEMINI_KEY, xai_api_key=None)
    p_gem = build_llm_provider(only_gemini)
    assert isinstance(p_gem, GeminiLLMProvider)
    assert p_gem.model_name == "gemini-2.5-flash"

    only_grok = AppSettings(gemini_api_key="   ", xai_api_key=XAI_KEY)
    p_grok = build_llm_provider(only_grok)
    assert isinstance(p_grok, GrokLLMProvider)
    assert p_grok.model_name == "grok-3-mini"

    neither = AppSettings(gemini_api_key=None, xai_api_key=None)
    with pytest.raises(LLMConfigurationError):
        build_llm_provider(neither)

    # SECURITY INVARIANT: SandboxSettings must never gain LLM credentials.
    sandbox_fields = set(SandboxSettings.model_fields)
    assert "gemini_api_key" not in sandbox_fields
    assert "xai_api_key" not in sandbox_fields
    assert "gemini_model" not in sandbox_fields
    assert "xai_model" not in sandbox_fields

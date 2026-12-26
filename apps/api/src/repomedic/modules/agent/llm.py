"""Typed LLMProvider abstraction: Gemini primary, Grok xAI fallback, and offline fake."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from repomedic.core.config import AppSettings
from repomedic.core.logging import get_logger
from repomedic.modules.agent.pricing import COST_QUANTUM, calculate_cost_usd
from repomedic.modules.agent.registry import ToolDefinition

logger = get_logger(__name__)

_GEMINI_API_BASE: str = "https://generativelanguage.googleapis.com/v1beta/models"
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_UNSUPPORTED_GEMINI_SCHEMA_KEYS: frozenset[str] = frozenset(
    {"$defs", "definitions", "additionalProperties", "title", "default", "$schema", "$id"}
)


class LLMError(Exception):
    """Base exception for LLM provider configuration, transport, and parsing failures."""


class LLMConfigurationError(LLMError):
    """Raised when required LLM credentials or settings are missing."""


class LLMProviderError(LLMError):
    """Raised when a provider call fails (eligible for fallback in `FallbackLLMProvider`)."""


class LLMResponseParseError(LLMProviderError):
    """Raised when a provider returns malformed JSON or an unexpected response shape."""


class LLMToolCall(BaseModel):
    """Normalized tool/function call emitted by an LLM provider."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class LLMMessage(BaseModel):
    """Provider-agnostic conversation message."""

    model_config = ConfigDict(frozen=True)

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: tuple[LLMToolCall, ...] = ()
    tool_call_id: str | None = None
    tool_name: str | None = None


class LLMUsage(BaseModel):
    """Normalized token and USD cost accounting metadata for a single LLM call."""

    model_config = ConfigDict(frozen=True)

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    cost_usd: Decimal = Field(ge=Decimal("0"))

    @field_validator("cost_usd")
    @classmethod
    def _quantize_cost(cls, value: Decimal) -> Decimal:
        return value.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)


class LLMResponse(BaseModel):
    """Normalized response returned by every `LLMProvider` implementation."""

    model_config = ConfigDict(frozen=True)

    provider: str
    model: str
    content: str
    tool_calls: tuple[LLMToolCall, ...] = ()
    usage: LLMUsage
    finish_reason: str
    latency_ms: int = Field(ge=0)
    fallback_used: bool = False


class LLMProvider(Protocol):
    """Typed provider interface decoupling orchestration from vendor REST APIs."""

    @property
    def provider_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse: ...


def _sanitize_secret(text: str, api_key: str) -> str:
    return text.replace(api_key, "[REDACTED]")


def _resolve_local_ref(ref: str, defs: Mapping[str, Any]) -> Mapping[str, Any] | None:
    if ref.startswith("#/$defs/"):
        key = ref.removeprefix("#/$defs/")
        target = defs.get(key)
        return target if isinstance(target, Mapping) else None
    if ref.startswith("#/definitions/"):
        key = ref.removeprefix("#/definitions/")
        target = defs.get(key)
        return target if isinstance(target, Mapping) else None
    return None


def _sanitize_schema_node(
    node: Mapping[str, Any],
    defs: Mapping[str, Any],
    visiting: frozenset[str],
) -> dict[str, Any]:
    ref = node.get("$ref")
    if isinstance(ref, str) and ref not in visiting:
        resolved = _resolve_local_ref(ref, defs)
        if resolved is not None:
            merged: dict[str, Any] = dict(resolved)
            for key, val in node.items():
                if key != "$ref":
                    merged[key] = val
            return _sanitize_schema_node(merged, defs, visiting | {ref})

    raw_any_of = node.get("anyOf")
    if isinstance(raw_any_of, list):
        non_null: list[Mapping[str, Any]] = []
        has_null = False
        for option in raw_any_of:
            if isinstance(option, Mapping):
                if option.get("type") == "null":
                    has_null = True
                else:
                    non_null.append(option)
        if len(non_null) == 1:
            collapsed = _sanitize_schema_node(non_null[0], defs, visiting)
            if has_null:
                collapsed["nullable"] = True
            for key, val in node.items():
                if key in _UNSUPPORTED_GEMINI_SCHEMA_KEYS or key in ("anyOf", "$ref"):
                    continue
                if key not in collapsed:
                    collapsed[key] = val
            return collapsed

    out: dict[str, Any] = {}
    for key, val in node.items():
        if key in _UNSUPPORTED_GEMINI_SCHEMA_KEYS or key == "$ref":
            continue
        if key == "properties" and isinstance(val, Mapping):
            out["properties"] = {
                str(prop_name): (
                    _sanitize_schema_node(prop_schema, defs, visiting)
                    if isinstance(prop_schema, Mapping)
                    else prop_schema
                )
                for prop_name, prop_schema in val.items()
            }
        elif key == "items" and isinstance(val, Mapping):
            out["items"] = _sanitize_schema_node(val, defs, visiting)
        elif key == "anyOf" and isinstance(val, list):
            out["anyOf"] = [
                _sanitize_schema_node(item, defs, visiting) if isinstance(item, Mapping) else item
                for item in val
            ]
        else:
            out[key] = val
    return out


def sanitize_schema_for_gemini(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a Pydantic JSON Schema into a Gemini-compatible schema object.

    Dereferences local `$defs`/`$ref`, collapses nullable `anyOf` unions into
    `nullable: True`, and strips unsupported keywords (`$defs`, `definitions`,
    `additionalProperties`, `title`, `default`, `$schema`, `$id`).
    """
    defs: dict[str, Any] = {}
    raw_defs = schema.get("$defs")
    if isinstance(raw_defs, Mapping):
        defs.update(raw_defs)
    raw_definitions = schema.get("definitions")
    if isinstance(raw_definitions, Mapping):
        defs.update(raw_definitions)
    return _sanitize_schema_node(schema, defs, frozenset())


def _coerce_non_negative_int(value: object, *, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LLMResponseParseError(f"Expected non-negative integer token count, got {value!r}")
    return value


async def _post_json_with_retry(
    *,
    provider_label: str,
    api_key: str,
    url: str,
    headers: Mapping[str, str],
    payload: Mapping[str, Any],
    max_retries: int,
    base_backoff_seconds: float,
    timeout_seconds: float,
    http_client: httpx.AsyncClient | None,
    transport: httpx.AsyncBaseTransport | None,
) -> object:
    async def _send_all(client: httpx.AsyncClient) -> object:
        last_error = "unknown error"
        for attempt in range(max_retries + 1):
            try:
                response = await client.post(url, headers=dict(headers), json=dict(payload))
            except httpx.TransportError as exc:
                last_error = _sanitize_secret(f"{type(exc).__name__}: {exc}", api_key)
                if attempt < max_retries:
                    await asyncio.sleep(base_backoff_seconds * (2**attempt))
                    continue
                raise LLMProviderError(
                    f"{provider_label} transport failed after {attempt + 1} attempts: {last_error}"
                ) from None

            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise LLMResponseParseError(
                        f"{provider_label} returned invalid JSON: "
                        f"{_sanitize_secret(str(exc), api_key)}"
                    ) from None

            body_preview = _sanitize_secret(response.text[:300], api_key)
            last_error = f"HTTP {response.status_code}: {body_preview}"
            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < max_retries:
                await asyncio.sleep(base_backoff_seconds * (2**attempt))
                continue

            raise LLMProviderError(f"{provider_label} request failed: {last_error}")

        raise LLMProviderError(f"{provider_label} request failed: {last_error}")

    if http_client is not None:
        return await _send_all(http_client)

    async with httpx.AsyncClient(transport=transport, timeout=timeout_seconds) as client:
        return await _send_all(client)


class GeminiLLMProvider:
    """Google Gemini REST `generateContent` reasoning provider (ADR-0002 primary)."""

    def __init__(
        self,
        *,
        api_key: str,
        model_name: str = "gemini-2.5-flash",
        max_retries: int = 3,
        base_backoff_seconds: float = 0.5,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("api_key must be non-empty")
        cleaned_model = model_name.strip().removeprefix("models/")
        if not cleaned_model:
            raise ValueError("model_name must be non-empty")

        self._api_key = cleaned_key
        self._model_name = cleaned_model
        self._max_retries = max_retries
        self._base_backoff_seconds = base_backoff_seconds
        self._timeout_seconds = timeout_seconds
        self._http_client = http_client
        self._transport = transport

    def __repr__(self) -> str:
        return f"GeminiLLMProvider(model_name={self._model_name!r})"

    @property
    def provider_name(self) -> str:
        return "gemini"

    @property
    def model_name(self) -> str:
        return self._model_name

    def _build_payload(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition],
        response_schema: type[BaseModel] | None,
        temperature: float,
        max_output_tokens: int,
    ) -> dict[str, Any]:
        system_chunks: list[str] = []
        contents: list[dict[str, Any]] = []
        pending_tool_parts: list[dict[str, Any]] = []

        def _flush_tool_parts() -> None:
            if pending_tool_parts:
                contents.append({"role": "user", "parts": list(pending_tool_parts)})
                pending_tool_parts.clear()

        for msg in messages:
            if msg.role == "system":
                if msg.content:
                    system_chunks.append(msg.content)
                continue

            if msg.role == "tool":
                pending_tool_parts.append(
                    {
                        "functionResponse": {
                            "name": msg.tool_name or msg.tool_call_id or "tool",
                            "response": {"result": msg.content},
                        }
                    }
                )
                continue

            _flush_tool_parts()
            if msg.role == "user":
                contents.append({"role": "user", "parts": [{"text": msg.content}]})
            else:
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
                contents.append({"role": "model", "parts": parts or [{"text": ""}]})

        _flush_tool_parts()

        generation_config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
        }
        if response_schema is not None:
            generation_config["responseMimeType"] = "application/json"
            generation_config["responseSchema"] = sanitize_schema_for_gemini(
                response_schema.model_json_schema()
            )

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_chunks:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_chunks)}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name.value,
                            "description": tool.description,
                            "parameters": sanitize_schema_for_gemini(tool.input_schema),
                        }
                        for tool in tools
                    ]
                }
            ]
        return payload

    def _parse_response(self, data: object, *, latency_ms: int) -> LLMResponse:
        if not isinstance(data, dict):
            raise LLMResponseParseError("Gemini response payload is not a JSON object")

        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise LLMResponseParseError("Gemini response missing non-empty 'candidates' list")

        first = candidates[0]
        if not isinstance(first, dict):
            raise LLMResponseParseError("Gemini candidate[0] is not a JSON object")

        content_obj = first.get("content")
        if not isinstance(content_obj, dict):
            raise LLMResponseParseError("Gemini candidate[0] missing 'content' object")

        parts = content_obj.get("parts", [])
        if not isinstance(parts, list):
            raise LLMResponseParseError("Gemini candidate[0].content.parts is not a list")

        text_chunks: list[str] = []
        tool_calls: list[LLMToolCall] = []
        for idx, part in enumerate(parts):
            if not isinstance(part, dict):
                raise LLMResponseParseError(f"Gemini content part {idx} is not an object")
            raw_text = part.get("text")
            if isinstance(raw_text, str):
                text_chunks.append(raw_text)
            raw_fc = part.get("functionCall")
            if raw_fc is not None:
                if not isinstance(raw_fc, dict):
                    raise LLMResponseParseError(f"Gemini functionCall part {idx} is not an object")
                name = raw_fc.get("name")
                if not isinstance(name, str) or not name.strip():
                    raise LLMResponseParseError(f"Gemini functionCall part {idx} missing name")
                raw_args = raw_fc.get("args", {})
                if not isinstance(raw_args, dict):
                    raise LLMResponseParseError(
                        f"Gemini functionCall part {idx} 'args' must be an object"
                    )
                raw_id = raw_fc.get("id")
                call_id = raw_id if isinstance(raw_id, str) and raw_id else f"gemini_call_{idx}"
                tool_calls.append(LLMToolCall(id=call_id, name=name, arguments=raw_args))

        raw_usage = data.get("usageMetadata")
        usage_dict: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
        input_tokens = _coerce_non_negative_int(usage_dict.get("promptTokenCount"), default=0)
        output_tokens = _coerce_non_negative_int(usage_dict.get("candidatesTokenCount"), default=0)
        total_tokens = _coerce_non_negative_int(
            usage_dict.get("totalTokenCount"),
            default=input_tokens + output_tokens,
        )
        cost_usd = calculate_cost_usd(
            model_name=self._model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        raw_finish = first.get("finishReason")
        finish_reason = raw_finish if isinstance(raw_finish, str) and raw_finish else "STOP"

        return LLMResponse(
            provider=self.provider_name,
            model=self._model_name,
            content="".join(text_chunks),
            tool_calls=tuple(tool_calls),
            usage=LLMUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                cost_usd=cost_usd,
            ),
            finish_reason=finish_reason,
            latency_ms=latency_ms,
            fallback_used=False,
        )

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse:
        if not messages:
            raise ValueError("messages must not be empty")

        url = f"{_GEMINI_API_BASE}/{self._model_name}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        payload = self._build_payload(
            messages=messages,
            tools=tools,
            response_schema=response_schema,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        started = time.perf_counter()
        data = await _post_json_with_retry(
            provider_label="Gemini LLM",
            api_key=self._api_key,
            url=url,
            headers=headers,
            payload=payload,
            max_retries=self._max_retries,
            base_backoff_seconds=self._base_backoff_seconds,
            timeout_seconds=self._timeout_seconds,
            http_client=self._http_client,
            transport=self._transport,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        return self._parse_response(data, latency_ms=latency_ms)


class GrokLLMProvider:
    """xAI Grok OpenAI-compatible chat completions provider (ADR-0002 fallback)."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.x.ai/v1",
        model_name: str = "grok-3-mini",
        max_retries: int = 3,
        base_backoff_seconds: float = 0.5,
        timeout_seconds: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("api_key must be non-empty")
        cleaned_base = base_url.strip().rstrip("/")
        if not cleaned_base:
            raise ValueError("base_url must be non-empty")
        cleaned_model = model_name.strip()
        if not cleaned_model:
            raise ValueError("model_name must be non-empty")

        self._api_key = cleaned_key
        self._base_url = cleaned_base
        self._model_name = cleaned_model
        self._max_retries = max_retries
        self._base_backoff_seconds = base_backoff_seconds
        self._timeout_seconds = timeout_seconds
        self._http_client = http_client
        self._transport = transport

    def __repr__(self) -> str:
        return f"GrokLLMProvider(base_url={self._base_url!r}, model_name={self._model_name!r})"

    @property
    def provider_name(self) -> str:
        return "grok"

    @property
    def model_name(self) -> str:
        return self._model_name

    def _build_payload(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition],
        response_schema: type[BaseModel] | None,
        temperature: float,
        max_output_tokens: int,
    ) -> dict[str, Any]:
        serialized_messages: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role in ("system", "user"):
                serialized_messages.append({"role": msg.role, "content": msg.content})
            elif msg.role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": msg.content}
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments),
                            },
                        }
                        for tc in msg.tool_calls
                    ]
                serialized_messages.append(entry)
            else:
                tool_entry: dict[str, Any] = {
                    "role": "tool",
                    "content": msg.content,
                    "tool_call_id": msg.tool_call_id or "",
                }
                if msg.tool_name is not None:
                    tool_entry["name"] = msg.tool_name
                serialized_messages.append(tool_entry)

        payload: dict[str, Any] = {
            "model": self._model_name,
            "messages": serialized_messages,
            "temperature": temperature,
            "max_tokens": max_output_tokens,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name.value,
                        "description": tool.description,
                        "parameters": tool.input_schema,
                    },
                }
                for tool in tools
            ]
        if response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": response_schema.__name__,
                    "strict": True,
                    "schema": response_schema.model_json_schema(),
                },
            }
        return payload

    def _parse_response(self, data: object, *, latency_ms: int) -> LLMResponse:
        if not isinstance(data, dict):
            raise LLMResponseParseError("Grok response payload is not a JSON object")

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMResponseParseError("Grok response missing non-empty 'choices' list")

        first = choices[0]
        if not isinstance(first, dict):
            raise LLMResponseParseError("Grok choice[0] is not a JSON object")

        message = first.get("message")
        if not isinstance(message, dict):
            raise LLMResponseParseError("Grok choice[0] missing 'message' object")

        raw_content = message.get("content")
        if raw_content is None:
            content = ""
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            raise LLMResponseParseError("Grok message.content must be a string or null")

        raw_tool_calls = message.get("tool_calls")
        tool_calls: list[LLMToolCall] = []
        if raw_tool_calls is not None:
            if not isinstance(raw_tool_calls, list):
                raise LLMResponseParseError("Grok message.tool_calls must be a list")
            for idx, item in enumerate(raw_tool_calls):
                if not isinstance(item, dict):
                    raise LLMResponseParseError(f"Grok tool_calls[{idx}] is not an object")
                call_id = item.get("id")
                if not isinstance(call_id, str) or not call_id.strip():
                    raise LLMResponseParseError(f"Grok tool_calls[{idx}] missing string 'id'")
                fn = item.get("function")
                if not isinstance(fn, dict):
                    raise LLMResponseParseError(f"Grok tool_calls[{idx}] missing 'function' object")
                fn_name = fn.get("name")
                if not isinstance(fn_name, str) or not fn_name.strip():
                    raise LLMResponseParseError(f"Grok tool_calls[{idx}].function missing name")
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    parsed_args: dict[str, Any] = raw_args
                elif isinstance(raw_args, str):
                    try:
                        decoded: object = json.loads(raw_args)
                    except ValueError as exc:
                        raise LLMResponseParseError(
                            f"Grok tool_calls[{idx}].function.arguments is invalid JSON: {exc}"
                        ) from None
                    if not isinstance(decoded, dict):
                        raise LLMResponseParseError(
                            f"Grok tool_calls[{idx}].function.arguments must decode to a JSON "
                            "object"
                        )
                    parsed_args = decoded
                else:
                    raise LLMResponseParseError(
                        f"Grok tool_calls[{idx}].function.arguments must be a JSON string or object"
                    )
                tool_calls.append(LLMToolCall(id=call_id, name=fn_name, arguments=parsed_args))

        raw_usage = data.get("usage")
        usage_dict: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
        input_tokens = _coerce_non_negative_int(usage_dict.get("prompt_tokens"), default=0)
        output_tokens = _coerce_non_negative_int(usage_dict.get("completion_tokens"), default=0)
        total_tokens = _coerce_non_negative_int(
            usage_dict.get("total_tokens"),
            default=input_tokens + output_tokens,
        )
        cost_usd = calculate_cost_usd(
            model_name=self._model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        raw_finish = first.get("finish_reason")
        finish_reason = raw_finish if isinstance(raw_finish, str) and raw_finish else "stop"

        return LLMResponse(
            provider=self.provider_name,
            model=self._model_name,
            content=content,
            tool_calls=tuple(tool_calls),
            usage=LLMUsage(
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                cost_usd=cost_usd,
            ),
            finish_reason=finish_reason,
            latency_ms=latency_ms,
            fallback_used=False,
        )

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse:
        if not messages:
            raise ValueError("messages must not be empty")

        url = f"{self._base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = self._build_payload(
            messages=messages,
            tools=tools,
            response_schema=response_schema,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        started = time.perf_counter()
        data = await _post_json_with_retry(
            provider_label="Grok LLM",
            api_key=self._api_key,
            url=url,
            headers=headers,
            payload=payload,
            max_retries=self._max_retries,
            base_backoff_seconds=self._base_backoff_seconds,
            timeout_seconds=self._timeout_seconds,
            http_client=self._http_client,
            transport=self._transport,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        return self._parse_response(data, latency_ms=latency_ms)


class FallbackLLMProvider:
    """Wraps a primary and fallback `LLMProvider`, switching on `LLMProviderError`."""

    def __init__(self, *, primary: LLMProvider, fallback: LLMProvider) -> None:
        self._primary = primary
        self._fallback = fallback

    @property
    def provider_name(self) -> str:
        return f"{self._primary.provider_name}->{self._fallback.provider_name}"

    @property
    def model_name(self) -> str:
        return self._primary.model_name

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse:
        if not messages:
            raise ValueError("messages must not be empty")

        try:
            return await self._primary.complete(
                messages=messages,
                tools=tools,
                response_schema=response_schema,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )
        except LLMProviderError as primary_exc:
            logger.warning(
                "llm.fallback_triggered",
                primary_provider=self._primary.provider_name,
                primary_model=self._primary.model_name,
                fallback_provider=self._fallback.provider_name,
                fallback_model=self._fallback.model_name,
                error_type=type(primary_exc).__name__,
                error=str(primary_exc),
            )
            try:
                fb_response = await self._fallback.complete(
                    messages=messages,
                    tools=tools,
                    response_schema=response_schema,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                )
            except LLMProviderError as fallback_exc:
                raise LLMProviderError(
                    f"Primary ({self._primary.provider_name}) failed: {primary_exc}; "
                    f"fallback ({self._fallback.provider_name}) failed: {fallback_exc}"
                ) from None
            return fb_response.model_copy(update={"fallback_used": True})


@dataclass(frozen=True, slots=True)
class RecordedLLMRequest:
    """Captured request metadata recorded by `FakeLLMProvider`."""

    messages: tuple[LLMMessage, ...]
    tools: tuple[ToolDefinition, ...]
    response_schema: type[BaseModel] | None
    temperature: float
    max_output_tokens: int


FakeLLMItem = LLMResponse | Exception | Callable[[RecordedLLMRequest], LLMResponse]


class FakeLLMProvider:
    """Deterministic offline `LLMProvider` driven by a scripted response queue."""

    def __init__(
        self,
        responses: Sequence[FakeLLMItem] = (),
        *,
        provider_name: str = "fake",
        model_name: str = "fake-llm-v1",
    ) -> None:
        self._queue: list[FakeLLMItem] = list(responses)
        self._provider_name = provider_name
        self._model_name = model_name
        self.requests: list[RecordedLLMRequest] = []

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def model_name(self) -> str:
        return self._model_name

    async def complete(
        self,
        *,
        messages: Sequence[LLMMessage],
        tools: Sequence[ToolDefinition] = (),
        response_schema: type[BaseModel] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int = 4096,
    ) -> LLMResponse:
        if not messages:
            raise ValueError("messages must not be empty")
        req = RecordedLLMRequest(
            messages=tuple(messages),
            tools=tuple(tools),
            response_schema=response_schema,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
        )
        self.requests.append(req)
        if not self._queue:
            raise LLMProviderError("FakeLLMProvider response queue exhausted")

        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(req)
        return item


def build_llm_provider(settings: AppSettings) -> LLMProvider:
    """Build the configured `LLMProvider` (Gemini primary -> Grok fallback) from `AppSettings`."""
    gemini_key = settings.gemini_api_key.strip() if settings.gemini_api_key else ""
    xai_key = settings.xai_api_key.strip() if settings.xai_api_key else ""

    gemini: GeminiLLMProvider | None = None
    if gemini_key:
        gemini = GeminiLLMProvider(api_key=gemini_key, model_name=settings.gemini_model)

    grok: GrokLLMProvider | None = None
    if xai_key:
        grok = GrokLLMProvider(
            api_key=xai_key,
            base_url=settings.xai_base_url,
            model_name=settings.xai_model,
        )

    if gemini is not None and grok is not None:
        return FallbackLLMProvider(primary=gemini, fallback=grok)
    if gemini is not None:
        return gemini
    if grok is not None:
        return grok
    raise LLMConfigurationError(
        "No LLM provider credentials configured; set GEMINI_API_KEY and/or XAI_API_KEY."
    )

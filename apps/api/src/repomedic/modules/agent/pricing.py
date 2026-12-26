"""Model pricing table, Decimal USD cost calculation, and per-run cost ledger."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType

from repomedic.core.logging import get_logger

logger = get_logger(__name__)

COST_QUANTUM: Decimal = Decimal("0.0001")
ZERO_COST_USD: Decimal = Decimal("0.0000")
_ONE_MILLION: Decimal = Decimal("1000000")


@dataclass(frozen=True, slots=True)
class ModelPricing:
    """Per-million-token USD pricing rates for an LLM model."""

    input_per_1m_usd: Decimal
    output_per_1m_usd: Decimal


FALLBACK_MODEL_PRICING: ModelPricing = ModelPricing(
    input_per_1m_usd=Decimal("5.00"),
    output_per_1m_usd=Decimal("15.00"),
)

DEFAULT_MODEL_PRICING: Mapping[str, ModelPricing] = MappingProxyType(
    {
        "gemini-2.5-pro": ModelPricing(
            input_per_1m_usd=Decimal("1.25"),
            output_per_1m_usd=Decimal("10.00"),
        ),
        "gemini-2.5-flash": ModelPricing(
            input_per_1m_usd=Decimal("0.30"),
            output_per_1m_usd=Decimal("2.50"),
        ),
        "gemini-2.0-flash": ModelPricing(
            input_per_1m_usd=Decimal("0.10"),
            output_per_1m_usd=Decimal("0.40"),
        ),
        "grok-3": ModelPricing(
            input_per_1m_usd=Decimal("3.00"),
            output_per_1m_usd=Decimal("15.00"),
        ),
        "grok-3-mini": ModelPricing(
            input_per_1m_usd=Decimal("0.30"),
            output_per_1m_usd=Decimal("0.50"),
        ),
        "grok-code-fast-1": ModelPricing(
            input_per_1m_usd=Decimal("0.20"),
            output_per_1m_usd=Decimal("1.50"),
        ),
    }
)


def _normalize_model_key(model_name: str) -> str:
    return model_name.strip().lower().removeprefix("models/")


def lookup_model_pricing(
    model_name: str,
    overrides: Mapping[str, ModelPricing] | None = None,
) -> ModelPricing:
    """Lookup pricing by normalized model identifier, falling back to a conservative rate."""
    normalized = _normalize_model_key(model_name)
    if overrides is not None:
        normalized_overrides = {_normalize_model_key(k): v for k, v in overrides.items()}
        if normalized in normalized_overrides:
            return normalized_overrides[normalized]
    if normalized in DEFAULT_MODEL_PRICING:
        return DEFAULT_MODEL_PRICING[normalized]

    logger.warning(
        "llm.pricing.fallback_used",
        model_name=normalized,
        input_per_1m_usd=str(FALLBACK_MODEL_PRICING.input_per_1m_usd),
        output_per_1m_usd=str(FALLBACK_MODEL_PRICING.output_per_1m_usd),
    )
    return FALLBACK_MODEL_PRICING


def calculate_cost_usd(
    *,
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    pricing: ModelPricing | None = None,
) -> Decimal:
    """Compute exact USD cost quantized to `Decimal('0.0001')` (`ROUND_HALF_UP`)."""
    if isinstance(input_tokens, bool) or input_tokens < 0:
        raise ValueError(f"input_tokens must be >= 0, got {input_tokens!r}")
    if isinstance(output_tokens, bool) or output_tokens < 0:
        raise ValueError(f"output_tokens must be >= 0, got {output_tokens!r}")

    effective = pricing if pricing is not None else lookup_model_pricing(model_name)
    raw_cost = (
        Decimal(input_tokens) * effective.input_per_1m_usd
        + Decimal(output_tokens) * effective.output_per_1m_usd
    ) / _ONE_MILLION
    return raw_cost.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class CostEntry:
    """Single recorded LLM usage entry in a `CostLedger`."""

    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    fallback_used: bool = False


class CostLedger:
    """In-memory accumulator tracking per-call token and USD usage for a run."""

    def __init__(self) -> None:
        self._entries: list[CostEntry] = []

    def record(
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: Decimal,
        fallback_used: bool = False,
    ) -> CostEntry:
        """Record a single LLM call's token counts and USD cost."""
        if isinstance(input_tokens, bool) or input_tokens < 0:
            raise ValueError(f"input_tokens must be >= 0, got {input_tokens!r}")
        if isinstance(output_tokens, bool) or output_tokens < 0:
            raise ValueError(f"output_tokens must be >= 0, got {output_tokens!r}")
        if cost_usd < ZERO_COST_USD:
            raise ValueError(f"cost_usd must be >= 0, got {cost_usd!r}")

        entry = CostEntry(
            provider=provider,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP),
            fallback_used=fallback_used,
        )
        self._entries.append(entry)
        return entry

    @property
    def entries(self) -> tuple[CostEntry, ...]:
        """Immutable snapshot of recorded entries in chronological order."""
        return tuple(self._entries)

    @property
    def total_input_tokens(self) -> int:
        return sum(entry.input_tokens for entry in self._entries)

    @property
    def total_output_tokens(self) -> int:
        return sum(entry.output_tokens for entry in self._entries)

    @property
    def total_tokens(self) -> int:
        return self.total_input_tokens + self.total_output_tokens

    @property
    def total_cost_usd(self) -> Decimal:
        total = sum((entry.cost_usd for entry in self._entries), start=ZERO_COST_USD)
        return total.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)

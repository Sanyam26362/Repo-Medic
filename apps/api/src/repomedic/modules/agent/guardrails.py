"""Deterministic agent guardrails: step/token/USD budgets, timeout, and loop detector."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from repomedic.modules.agent.llm import LLMUsage
from repomedic.modules.agent.pricing import COST_QUANTUM, CostLedger
from repomedic.modules.runs.models import RunState


class GuardrailViolationError(Exception):
    """Base exception raised when a deterministic agent guardrail is tripped."""

    def __init__(self, *, target_state: RunState, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.target_state = target_state
        self.reason = reason
        self.detail = detail


class BudgetExceededError(GuardrailViolationError):
    """Raised when step, token, or USD cost budget is exceeded."""

    def __init__(self, *, reason: str, detail: str) -> None:
        super().__init__(
            target_state=RunState.BUDGET_EXCEEDED,
            reason=reason,
            detail=detail,
        )


class RunTimedOutError(GuardrailViolationError):
    """Raised when the run wall-clock timeout is reached."""

    def __init__(self, *, detail: str, reason: str = "run_timed_out") -> None:
        super().__init__(
            target_state=RunState.TIMED_OUT,
            reason=reason,
            detail=detail,
        )


class DuplicateToolCallLoopError(GuardrailViolationError):
    """Raised when the agent repeats an identical tool call at the same workspace version."""

    def __init__(
        self,
        *,
        tool_name: str,
        args_hash: str,
        repeat_count: int,
        detail: str | None = None,
        reason: str = "duplicate_tool_call_loop",
    ) -> None:
        message = detail or (
            f"Duplicate tool call loop detected: {tool_name!r} (args_hash={args_hash[:12]}...) "
            f"repeated {repeat_count} times at same workspace version"
        )
        super().__init__(
            target_state=RunState.FAILED,
            reason=reason,
            detail=message,
        )
        self.tool_name = tool_name
        self.args_hash = args_hash
        self.repeat_count = repeat_count


class GuardrailConfig(BaseModel):
    """Strict configuration for deterministic run guardrails (SPEC.md §4)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_steps: int = Field(default=15, ge=1)
    max_tokens: int | None = Field(default=120_000, ge=1)
    max_cost_usd: Decimal | None = Field(default=Decimal("1.0000"), ge=Decimal("0"))
    timeout_seconds: float = Field(default=300.0, gt=0.0)
    max_duplicate_tool_calls: int = Field(default=2, ge=2)

    @field_validator("max_cost_usd")
    @classmethod
    def _quantize_max_cost(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        return value.quantize(COST_QUANTUM, rounding=ROUND_HALF_UP)

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_finite_timeout(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError(f"timeout_seconds must be finite, got {value!r}")
        return value


class DuplicateToolCallDetector:
    """Detects repeated identical `(tool_name, args_hash)` calls per `workspace_version`."""

    def __init__(self, *, max_duplicate_tool_calls: int = 2) -> None:
        if max_duplicate_tool_calls < 2:
            raise ValueError(
                f"max_duplicate_tool_calls must be >= 2, got {max_duplicate_tool_calls}"
            )
        self._max_duplicate_tool_calls = max_duplicate_tool_calls
        self._counts: dict[tuple[str, str, int], int] = {}

    def check_and_record(
        self,
        tool_name: str,
        args_hash: str,
        *,
        workspace_version: int = 0,
    ) -> int:
        """Increment call count for `(tool_name, args_hash, workspace_version)` or abort loop."""
        if workspace_version < 0:
            raise ValueError(f"workspace_version must be >= 0, got {workspace_version}")
        key = (tool_name, args_hash, workspace_version)
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        if count >= self._max_duplicate_tool_calls:
            raise DuplicateToolCallLoopError(
                tool_name=tool_name,
                args_hash=args_hash,
                repeat_count=count,
            )
        return count


class GuardrailTracker:
    """Tracks run steps, token/USD budget, wall-clock timeout, and duplicate tool-call loops."""

    def __init__(
        self,
        config: GuardrailConfig,
        *,
        ledger: CostLedger | None = None,
        clock: Callable[[], float] = time.monotonic,
        initial_steps_used: int = 0,
    ) -> None:
        if isinstance(initial_steps_used, bool) or initial_steps_used < 0:
            raise ValueError(
                f"initial_steps_used must be a non-negative integer, got {initial_steps_used!r}"
            )
        self._config = config
        self._ledger = ledger if ledger is not None else CostLedger()
        self._clock = clock
        self._started_at: float = clock()
        self._steps_used: int = initial_steps_used
        self._loop_detector = DuplicateToolCallDetector(
            max_duplicate_tool_calls=config.max_duplicate_tool_calls
        )

    @property
    def config(self) -> GuardrailConfig:
        return self._config

    @property
    def ledger(self) -> CostLedger:
        return self._ledger

    @property
    def steps_used(self) -> int:
        return self._steps_used

    def elapsed_seconds(self) -> float:
        """Elapsed monotonic wall-clock seconds since tracker creation."""
        return max(0.0, self._clock() - self._started_at)

    def remaining_timeout_seconds(self) -> float:
        """Remaining wall-clock seconds before timeout, clamped to `>= 0.0`."""
        return max(0.0, self._config.timeout_seconds - self.elapsed_seconds())

    def check_timeout(self) -> None:
        """Raise `RunTimedOutError` if elapsed time reached or exceeded `timeout_seconds`."""
        elapsed = self.elapsed_seconds()
        if elapsed >= self._config.timeout_seconds:
            raise RunTimedOutError(
                detail=(
                    f"Run timed out after {elapsed:.2f}s "
                    f"(limit {self._config.timeout_seconds:.2f}s)"
                )
            )

    def _check_token_and_cost_ceilings(self) -> None:
        if (
            self._config.max_tokens is not None
            and self._ledger.total_tokens > self._config.max_tokens
        ):
            raise BudgetExceededError(
                reason="max_tokens_exceeded",
                detail=(
                    f"Token budget exceeded: {self._ledger.total_tokens} > "
                    f"{self._config.max_tokens}"
                ),
            )
        if (
            self._config.max_cost_usd is not None
            and self._ledger.total_cost_usd > self._config.max_cost_usd
        ):
            raise BudgetExceededError(
                reason="max_cost_usd_exceeded",
                detail=(
                    f"USD cost budget exceeded: ${self._ledger.total_cost_usd} > "
                    f"${self._config.max_cost_usd}"
                ),
            )

    def check_budget(self) -> None:
        """Verify timeout, step budget, token ceiling, and USD cost ceiling."""
        self.check_timeout()
        if self._steps_used >= self._config.max_steps:
            raise BudgetExceededError(
                reason="max_steps_exceeded",
                detail=f"Step budget exceeded: {self._steps_used} >= {self._config.max_steps}",
            )
        self._check_token_and_cost_ceilings()

    def consume_step(self) -> int:
        """Check timeout and budget, then increment and return 1-indexed `steps_used`."""
        self.check_budget()
        self._steps_used += 1
        return self._steps_used

    def record_llm_usage(
        self,
        *,
        provider: str,
        model: str,
        usage: LLMUsage,
        fallback_used: bool = False,
    ) -> None:
        """Record LLM usage into the cost ledger and enforce token/USD ceilings immediately."""
        self._ledger.record(
            provider=provider,
            model=model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cost_usd=usage.cost_usd,
            fallback_used=fallback_used,
        )
        self._check_token_and_cost_ceilings()

    def check_and_record_tool_call(
        self,
        tool_name: str,
        args_hash: str,
        *,
        workspace_version: int = 0,
    ) -> int:
        """Delegate duplicate tool-call loop detection to `DuplicateToolCallDetector`."""
        return self._loop_detector.check_and_record(
            tool_name,
            args_hash,
            workspace_version=workspace_version,
        )

    def snapshot(self) -> dict[str, object]:
        """Return a JSON-serializable summary suitable for `run_events` metadata."""
        return {
            "steps_used": self._steps_used,
            "max_steps": self._config.max_steps,
            "tokens_used": self._ledger.total_tokens,
            "max_tokens": self._config.max_tokens,
            "cost_usd": str(self._ledger.total_cost_usd),
            "max_cost_usd": (
                str(self._config.max_cost_usd)
                if self._config.max_cost_usd is not None
                else None
            ),
            "elapsed_seconds": round(self.elapsed_seconds(), 4),
            "timeout_seconds": self._config.timeout_seconds,
        }

"""Explicit pure-domain run state machine matching docs/ARCHITECTURE.md §4."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from types import MappingProxyType

from repomedic.modules.runs.models import RunState

TERMINAL_STATES: frozenset[RunState] = frozenset(
    {
        RunState.PR_CREATED,
        RunState.FAILED,
        RunState.BUDGET_EXCEEDED,
        RunState.TIMED_OUT,
        RunState.LOW_CONFIDENCE,
    }
)

ALLOWED_TRANSITIONS: Mapping[RunState, frozenset[RunState]] = MappingProxyType(
    {
        RunState.QUEUED: frozenset(
            {
                RunState.INDEXING,
                RunState.FAILED,
                RunState.TIMED_OUT,
            }
        ),
        RunState.INDEXING: frozenset(
            {
                RunState.RETRIEVING,
                RunState.FAILED,
                RunState.TIMED_OUT,
            }
        ),
        RunState.RETRIEVING: frozenset(
            {
                RunState.DIAGNOSING,
                RunState.FAILED,
                RunState.TIMED_OUT,
            }
        ),
        RunState.DIAGNOSING: frozenset(
            {
                RunState.PATCHING,
                RunState.LOW_CONFIDENCE,
                RunState.FAILED,
                RunState.TIMED_OUT,
                RunState.BUDGET_EXCEEDED,
            }
        ),
        RunState.PATCHING: frozenset(
            {
                RunState.VERIFYING,
                RunState.FAILED,
                RunState.TIMED_OUT,
                RunState.BUDGET_EXCEEDED,
            }
        ),
        RunState.VERIFYING: frozenset(
            {
                RunState.PR_CREATED,
                RunState.DIAGNOSING,
                RunState.FAILED,
                RunState.TIMED_OUT,
                RunState.BUDGET_EXCEEDED,
            }
        ),
        RunState.PR_CREATED: frozenset(),
        RunState.FAILED: frozenset(),
        RunState.BUDGET_EXCEEDED: frozenset(),
        RunState.TIMED_OUT: frozenset(),
        RunState.LOW_CONFIDENCE: frozenset(),
    }
)


class RunStateMachineError(Exception):
    """Base exception for explicit run state machine errors."""


class RunNotFoundError(RunStateMachineError):
    """Raised when a target run row does not exist."""

    def __init__(self, *, run_id: uuid.UUID) -> None:
        self.run_id = run_id
        super().__init__(f"Run {run_id} not found")


class InvalidStateTransitionError(RunStateMachineError):
    """Raised when attempting a transition disallowed by ALLOWED_TRANSITIONS."""

    def __init__(
        self,
        *,
        from_state: RunState,
        to_state: RunState,
        run_id: uuid.UUID | None = None,
    ) -> None:
        self.run_id = run_id
        self.from_state = from_state
        self.to_state = to_state
        prefix = f"Run {run_id}: " if run_id is not None else ""
        super().__init__(
            f"{prefix}invalid state transition {from_state.value} -> {to_state.value}"
        )


class OptimisticLockError(RunStateMachineError):
    """Raised when a run's persisted version does not match expected_version."""

    def __init__(
        self,
        *,
        run_id: uuid.UUID,
        expected_version: int,
        actual_version: int,
    ) -> None:
        self.run_id = run_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Run {run_id} version conflict: expected {expected_version}, found {actual_version}"
        )


def is_terminal(state: RunState) -> bool:
    """Return True if the given state has no outgoing transitions."""
    return state in TERMINAL_STATES


def can_transition(from_state: RunState, to_state: RunState) -> bool:
    """Return True if transitioning from `from_state` to `to_state` is legal."""
    return to_state in ALLOWED_TRANSITIONS[from_state]


def validate_transition(
    from_state: RunState,
    to_state: RunState,
    *,
    run_id: uuid.UUID | None = None,
) -> None:
    """Validate a transition or raise InvalidStateTransitionError."""
    if not can_transition(from_state, to_state):
        raise InvalidStateTransitionError(
            from_state=from_state,
            to_state=to_state,
            run_id=run_id,
        )

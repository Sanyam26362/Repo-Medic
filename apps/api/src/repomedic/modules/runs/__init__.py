"""Runs domain module (Phase 1, 6): PostgreSQL state machine, run_steps, and SSE events."""

from repomedic.modules.runs.models import (
    OutboxEvent,
    Patch,
    Run,
    RunEvent,
    RunState,
    RunStep,
    RunStepStatus,
)
from repomedic.modules.runs.service import (
    TransitionResult,
    append_run_event,
    transition_run_state,
)
from repomedic.modules.runs.state_machine import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    InvalidStateTransitionError,
    OptimisticLockError,
    RunNotFoundError,
    RunStateMachineError,
    can_transition,
    is_terminal,
    validate_transition,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "TERMINAL_STATES",
    "InvalidStateTransitionError",
    "OptimisticLockError",
    "OutboxEvent",
    "Patch",
    "Run",
    "RunEvent",
    "RunNotFoundError",
    "RunState",
    "RunStateMachineError",
    "RunStep",
    "RunStepStatus",
    "TransitionResult",
    "append_run_event",
    "can_transition",
    "is_terminal",
    "transition_run_state",
    "validate_transition",
]

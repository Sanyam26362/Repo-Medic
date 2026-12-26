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
from repomedic.modules.runs.outbox import (
    OutboxRelay,
    RelayBatchResult,
    backoff_seconds,
    enqueue_outbox_event,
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
from repomedic.modules.runs.worker_consumer import (
    WorkerStreamSpec,
    consume_once,
    process_raw_message,
    run_worker_loop,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "TERMINAL_STATES",
    "InvalidStateTransitionError",
    "OptimisticLockError",
    "OutboxEvent",
    "OutboxRelay",
    "Patch",
    "RelayBatchResult",
    "Run",
    "RunEvent",
    "RunNotFoundError",
    "RunState",
    "RunStateMachineError",
    "RunStep",
    "RunStepStatus",
    "TransitionResult",
    "WorkerStreamSpec",
    "append_run_event",
    "backoff_seconds",
    "can_transition",
    "consume_once",
    "enqueue_outbox_event",
    "is_terminal",
    "process_raw_message",
    "run_worker_loop",
    "transition_run_state",
    "validate_transition",
]

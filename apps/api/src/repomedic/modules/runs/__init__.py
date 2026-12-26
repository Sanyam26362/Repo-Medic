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
from repomedic.modules.runs.pubsub import (
    parse_last_event_id,
    publish_run_events,
    run_events_channel,
    stream_run_events,
)
from repomedic.modules.runs.service import (
    TransitionResult,
    append_run_event,
    clear_pending_run_events,
    commit_and_publish_run_events,
    pop_pending_run_events,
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
    "clear_pending_run_events",
    "commit_and_publish_run_events",
    "consume_once",
    "enqueue_outbox_event",
    "is_terminal",
    "parse_last_event_id",
    "pop_pending_run_events",
    "process_raw_message",
    "publish_run_events",
    "run_events_channel",
    "run_worker_loop",
    "stream_run_events",
    "transition_run_state",
    "validate_transition",
]

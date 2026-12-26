"""Offline unit tests for the explicit 11x11 run state machine matrix."""

from __future__ import annotations

import uuid

import pytest

from repomedic.modules.runs.models import RunState
from repomedic.modules.runs.state_machine import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATES,
    InvalidStateTransitionError,
    can_transition,
    is_terminal,
    validate_transition,
)

ALL_STATES: tuple[RunState, ...] = tuple(RunState)
ALL_PAIRS: list[tuple[RunState, RunState]] = [
    (from_state, to_state) for from_state in ALL_STATES for to_state in ALL_STATES
]

EXPECTED_ALLOWED_EDGES: frozenset[tuple[RunState, RunState]] = frozenset(
    {
        # QUEUED
        (RunState.QUEUED, RunState.INDEXING),
        (RunState.QUEUED, RunState.FAILED),
        (RunState.QUEUED, RunState.TIMED_OUT),
        # INDEXING
        (RunState.INDEXING, RunState.RETRIEVING),
        (RunState.INDEXING, RunState.FAILED),
        (RunState.INDEXING, RunState.TIMED_OUT),
        # RETRIEVING
        (RunState.RETRIEVING, RunState.DIAGNOSING),
        (RunState.RETRIEVING, RunState.FAILED),
        (RunState.RETRIEVING, RunState.TIMED_OUT),
        # DIAGNOSING
        (RunState.DIAGNOSING, RunState.PATCHING),
        (RunState.DIAGNOSING, RunState.LOW_CONFIDENCE),
        (RunState.DIAGNOSING, RunState.FAILED),
        (RunState.DIAGNOSING, RunState.TIMED_OUT),
        (RunState.DIAGNOSING, RunState.BUDGET_EXCEEDED),
        # PATCHING
        (RunState.PATCHING, RunState.VERIFYING),
        (RunState.PATCHING, RunState.FAILED),
        (RunState.PATCHING, RunState.TIMED_OUT),
        (RunState.PATCHING, RunState.BUDGET_EXCEEDED),
        # VERIFYING
        (RunState.VERIFYING, RunState.PR_CREATED),
        (RunState.VERIFYING, RunState.DIAGNOSING),
        (RunState.VERIFYING, RunState.FAILED),
        (RunState.VERIFYING, RunState.TIMED_OUT),
        (RunState.VERIFYING, RunState.BUDGET_EXCEEDED),
    }
)


def test_allowed_transitions_covers_every_run_state() -> None:
    assert len(ALL_STATES) == 11
    assert len(ALL_PAIRS) == 121
    assert len(EXPECTED_ALLOWED_EDGES) == 23
    assert set(ALLOWED_TRANSITIONS.keys()) == set(ALL_STATES)
    expected_terminal = frozenset(
        {
            RunState.PR_CREATED,
            RunState.FAILED,
            RunState.BUDGET_EXCEEDED,
            RunState.TIMED_OUT,
            RunState.LOW_CONFIDENCE,
        }
    )
    assert expected_terminal == TERMINAL_STATES
    for state in TERMINAL_STATES:
        assert is_terminal(state) is True
        assert ALLOWED_TRANSITIONS[state] == frozenset()
    for state in set(ALL_STATES) - TERMINAL_STATES:
        assert is_terminal(state) is False


@pytest.mark.parametrize(("from_state", "to_state"), ALL_PAIRS)
def test_full_121_pair_transition_matrix(from_state: RunState, to_state: RunState) -> None:
    expected_allowed = (from_state, to_state) in EXPECTED_ALLOWED_EDGES
    assert can_transition(from_state, to_state) is expected_allowed

    if expected_allowed:
        validate_transition(from_state, to_state)
    else:
        run_id = uuid.uuid4()
        with pytest.raises(InvalidStateTransitionError) as exc_info:
            validate_transition(from_state, to_state, run_id=run_id)
        err = exc_info.value
        assert err.run_id == run_id
        assert err.from_state is from_state
        assert err.to_state is to_state


def test_explicit_key_transitions_and_disallowed_shortcuts() -> None:
    assert can_transition(RunState.VERIFYING, RunState.DIAGNOSING) is True
    assert can_transition(RunState.DIAGNOSING, RunState.LOW_CONFIDENCE) is True

    assert can_transition(RunState.DIAGNOSING, RunState.PR_CREATED) is False
    assert can_transition(RunState.QUEUED, RunState.BUDGET_EXCEEDED) is False
    assert can_transition(RunState.INDEXING, RunState.LOW_CONFIDENCE) is False

    for state in ALL_STATES:
        assert can_transition(state, state) is False

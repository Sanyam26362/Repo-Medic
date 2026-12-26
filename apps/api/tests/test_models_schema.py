"""Offline schema and metadata invariant tests for Phase 1.1 ORM models."""

from __future__ import annotations

from sqlalchemy import BigInteger, CheckConstraint, DateTime, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID

from repomedic.core.models import ALL_MODELS, Base
from repomedic.modules.runs.models import RunState

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "repositories",
        "repo_snapshots",
        "webhook_deliveries",
        "issues",
        "runs",
        "run_steps",
        "run_events",
        "outbox_events",
        "patches",
        "pull_requests",
        "eval_runs",
    }
)

DEFERRED_PHASE2_TABLES: frozenset[str] = frozenset({"code_chunks", "code_symbols"})

EXPECTED_RUN_STATES: tuple[str, ...] = (
    "QUEUED",
    "INDEXING",
    "RETRIEVING",
    "DIAGNOSING",
    "PATCHING",
    "VERIFYING",
    "PR_CREATED",
    "FAILED",
    "BUDGET_EXCEEDED",
    "TIMED_OUT",
    "LOW_CONFIDENCE",
)


def _unique_constraint_columns(table_name: str) -> set[tuple[str, ...]]:
    table = Base.metadata.tables[table_name]
    return {
        tuple(col.name for col in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }


def test_metadata_contains_exact_phase1_tables() -> None:
    actual = set(Base.metadata.tables.keys())
    assert len(ALL_MODELS) == 11
    assert actual == EXPECTED_TABLES
    assert actual.isdisjoint(DEFERRED_PHASE2_TABLES)


def test_run_state_enum_and_check_constraint_match_architecture() -> None:
    assert tuple(state.value for state in RunState) == EXPECTED_RUN_STATES

    runs_table = Base.metadata.tables["runs"]
    state_checks = [
        constraint
        for constraint in runs_table.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name == "ck_runs_state_valid"
    ]
    assert len(state_checks) == 1
    sqltext = str(state_checks[0].sqltext)
    for state in EXPECTED_RUN_STATES:
        assert f"'{state}'" in sqltext


def test_primary_key_types_and_timestamps_use_timezone() -> None:
    uuid_tables = EXPECTED_TABLES - {"run_events", "outbox_events"}
    for table_name in uuid_tables:
        pk_col = Base.metadata.tables[table_name].c["id"]
        assert isinstance(pk_col.type, UUID), f"{table_name}.id must be UUID"

    for table_name in ("run_events", "outbox_events"):
        pk_col = Base.metadata.tables[table_name].c["id"]
        assert isinstance(pk_col.type, BigInteger), f"{table_name}.id must be BigInteger"
        assert pk_col.identity is not None, f"{table_name}.id must use Identity"

    for table_name, table in Base.metadata.tables.items():
        for col in table.columns:
            if isinstance(col.type, DateTime):
                assert col.type.timezone is True, f"{table_name}.{col.name} must be TIMESTAMPTZ"


def test_critical_unique_constraints_and_indexes_exist() -> None:
    assert ("owner", "name") in _unique_constraint_columns("repositories")
    assert ("repository_id", "commit_sha") in _unique_constraint_columns("repo_snapshots")
    assert ("delivery_id",) in _unique_constraint_columns("webhook_deliveries")
    assert ("repository_id", "issue_number") in _unique_constraint_columns("issues")
    assert ("run_id", "step_number") in _unique_constraint_columns("run_steps")
    assert ("run_id", "seq") in _unique_constraint_columns("run_events")
    assert ("repository_id", "pr_number") in _unique_constraint_columns("pull_requests")

    outbox_table = Base.metadata.tables["outbox_events"]
    outbox_indexes = {str(idx.name): idx for idx in outbox_table.indexes if idx.name is not None}
    assert "ix_outbox_events_unpublished" in outbox_indexes
    partial_idx = outbox_indexes["ix_outbox_events_unpublished"]
    assert [col.name for col in partial_idx.columns] == ["available_at", "id"]
    where_clause = partial_idx.dialect_options["postgresql"]["where"]
    assert str(where_clause) == "published_at IS NULL"

    runs_table = Base.metadata.tables["runs"]
    runs_indexes = {
        str(idx.name): [col.name for col in idx.columns]
        for idx in runs_table.indexes
        if idx.name is not None
    }
    assert runs_indexes["ix_runs_state_created_at"] == ["state", "created_at"]
    assert runs_indexes["ix_runs_commit_sha"] == ["commit_sha"]


def test_jsonb_columns_and_constraint_name_lengths() -> None:
    assert isinstance(Base.metadata.tables["repositories"].c["protected_paths"].type, JSONB)
    assert isinstance(Base.metadata.tables["webhook_deliveries"].c["payload"].type, JSONB)
    assert isinstance(Base.metadata.tables["outbox_events"].c["payload"].type, JSONB)
    assert isinstance(Base.metadata.tables["runs"].c["confidence_payload"].type, JSONB)
    assert isinstance(Base.metadata.tables["patches"].c["verification_logs"].type, JSONB)
    assert isinstance(Base.metadata.tables["eval_runs"].c["metrics"].type, JSONB)

    for table in Base.metadata.tables.values():
        for constraint in table.constraints:
            if isinstance(constraint.name, str):
                assert len(constraint.name) <= 63, f"Constraint name too long: {constraint.name}"
        for idx in table.indexes:
            if isinstance(idx.name, str):
                assert len(idx.name) <= 63, f"Index name too long: {idx.name}"

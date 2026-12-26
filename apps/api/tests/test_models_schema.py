"""Offline schema and metadata invariant tests for Phase 1.1 & Phase 2.1 ORM models."""

from __future__ import annotations

from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, CheckConstraint, Computed, DateTime, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID

from repomedic.core.models import ALL_MODELS, Base
from repomedic.modules.indexing.models import EMBEDDING_DIMENSIONS
from repomedic.modules.runs.models import RunState

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "repositories",
        "repo_snapshots",
        "code_chunks",
        "code_symbols",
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


def test_metadata_contains_exact_registered_tables() -> None:
    actual = set(Base.metadata.tables.keys())
    assert len(ALL_MODELS) == 13
    assert actual == EXPECTED_TABLES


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
    assert (
        "snapshot_id",
        "file_path",
        "start_line",
        "end_line",
        "content_sha256",
    ) in _unique_constraint_columns("code_chunks")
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


def test_indexing_tables_vector_tsvector_and_indexes() -> None:
    chunks_table = Base.metadata.tables["code_chunks"]
    embedding_col = chunks_table.c["embedding"]
    assert isinstance(embedding_col.type, Vector)
    assert embedding_col.type.dim == EMBEDDING_DIMENSIONS == 768
    assert embedding_col.nullable is False

    search_tsv_col = chunks_table.c["search_tsv"]
    assert isinstance(search_tsv_col.type, TSVECTOR)
    assert isinstance(search_tsv_col.computed, Computed)
    assert search_tsv_col.computed.persisted is True
    assert search_tsv_col.nullable is False

    chunk_indexes = {str(idx.name): idx for idx in chunks_table.indexes if idx.name is not None}
    assert chunk_indexes["ix_code_chunks_embedding_hnsw"].dialect_options["postgresql"][
        "using"
    ] == "hnsw"
    assert chunk_indexes["ix_code_chunks_embedding_hnsw"].dialect_options["postgresql"]["ops"] == {
        "embedding": "vector_cosine_ops"
    }
    tsv_idx = chunk_indexes["ix_code_chunks_search_tsv"]
    assert tsv_idx.dialect_options["postgresql"]["using"] == "gin"
    assert [col.name for col in chunk_indexes["ix_code_chunks_snapshot_commit"].columns] == [
        "snapshot_id",
        "commit_sha",
    ]
    assert [col.name for col in chunk_indexes["ix_code_chunks_commit_file"].columns] == [
        "commit_sha",
        "file_path",
    ]

    symbols_table = Base.metadata.tables["code_symbols"]
    symbol_indexes = {
        str(idx.name): [col.name for col in idx.columns]
        for idx in symbols_table.indexes
        if idx.name is not None
    }
    assert symbol_indexes["ix_code_symbols_snapshot_name_kind"] == [
        "snapshot_id",
        "symbol_name",
        "entry_kind",
    ]
    assert symbol_indexes["ix_code_symbols_commit_file"] == ["commit_sha", "file_path"]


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

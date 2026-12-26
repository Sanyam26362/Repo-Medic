"""initial core schema

Revision ID: 0bf508211706
Revises:
Create Date: 2026-12-26 12:14:47.925381
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0bf508211706"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "eval_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("dataset_name", sa.String(length=255), nullable=False),
        sa.Column("retrieval_mode", sa.String(length=32), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=True),
        sa.Column(
            "metrics",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "retrieval_mode IN ('vector', 'lexical', 'hybrid')",
            name=op.f("ck_eval_runs_retrieval_mode_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_eval_runs")),
    )
    op.create_table(
        "outbox_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("topic", sa.String(length=128), nullable=False),
        sa.Column("aggregate_type", sa.String(length=64), nullable=False),
        sa.Column("aggregate_id", sa.String(length=128), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempts >= 0",
            name=op.f("ck_outbox_events_attempts_non_negative"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outbox_events")),
    )
    op.create_index(
        "ix_outbox_events_unpublished",
        "outbox_events",
        ["available_at", "id"],
        unique=False,
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.create_table(
        "repositories",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("owner", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "default_branch",
            sa.String(length=128),
            server_default=sa.text("'main'"),
            nullable=False,
        ),
        sa.Column(
            "test_command",
            sa.String(length=512),
            server_default=sa.text("'pytest'"),
            nullable=False,
        ),
        sa.Column(
            "protected_paths",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text('\'[".github/workflows/", "Dockerfile", ".env"]\'::jsonb'),
            nullable=False,
        ),
        sa.Column("installation_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repositories")),
        sa.UniqueConstraint(
            "owner",
            "name",
            name=op.f("uq_repositories_owner_name"),
        ),
    )
    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("delivery_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("signature_valid", sa.Boolean(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'RECEIVED'"),
            nullable=False,
        ),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('RECEIVED', 'PROCESSED', 'IGNORED', 'FAILED')",
            name=op.f("ck_webhook_deliveries_status_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_deliveries")),
        sa.UniqueConstraint(
            "delivery_id",
            name=op.f("uq_webhook_deliveries_delivery_id"),
        ),
    )
    op.create_index(
        "ix_webhook_deliveries_status_received_at",
        "webhook_deliveries",
        ["status", "received_at"],
        unique=False,
    )
    op.create_table(
        "issues",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("issue_number", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=512), nullable=False),
        sa.Column(
            "body",
            sa.Text(),
            server_default=sa.text("''"),
            nullable=False,
        ),
        sa.Column(
            "state",
            sa.String(length=32),
            server_default=sa.text("'OPEN'"),
            nullable=False,
        ),
        sa.Column("author", sa.String(length=128), nullable=True),
        sa.Column(
            "labels",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("url", sa.String(length=1024), nullable=False),
        sa.Column("github_issue_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('OPEN', 'CLOSED')",
            name=op.f("ck_issues_state_valid"),
        ),
        sa.CheckConstraint(
            "issue_number > 0",
            name=op.f("ck_issues_issue_number_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_issues_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_issues")),
        sa.UniqueConstraint(
            "repository_id",
            "issue_number",
            name=op.f("uq_issues_repository_id_issue_number"),
        ),
    )
    op.create_table(
        "repo_snapshots",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column(
            "index_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'INDEXING', 'READY', 'FAILED')",
            name=op.f("ck_repo_snapshots_status_valid"),
        ),
        sa.CheckConstraint(
            "index_version >= 1",
            name=op.f("ck_repo_snapshots_index_version_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_repo_snapshots_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repo_snapshots")),
        sa.UniqueConstraint(
            "repository_id",
            "commit_sha",
            name=op.f("uq_repo_snapshots_repository_id_commit_sha"),
        ),
    )
    op.create_index(
        "ix_repo_snapshots_repository_id_status",
        "repo_snapshots",
        ["repository_id", "status"],
        unique=False,
    )
    op.create_table(
        "runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("issue_id", sa.UUID(), nullable=False),
        sa.Column("repo_snapshot_id", sa.UUID(), nullable=True),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column(
            "state",
            sa.String(length=32),
            server_default=sa.text("'QUEUED'"),
            nullable=False,
        ),
        sa.Column(
            "version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column(
            "max_steps",
            sa.Integer(),
            server_default=sa.text("15"),
            nullable=False,
        ),
        sa.Column(
            "steps_used",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("max_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "tokens_used",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("max_cost_usd", sa.Numeric(precision=10, scale=4), nullable=True),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=10, scale=4),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("confidence_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('QUEUED', 'INDEXING', 'RETRIEVING', 'DIAGNOSING', "
            "'PATCHING', 'VERIFYING', 'PR_CREATED', 'FAILED', "
            "'BUDGET_EXCEEDED', 'TIMED_OUT', 'LOW_CONFIDENCE')",
            name=op.f("ck_runs_state_valid"),
        ),
        sa.CheckConstraint(
            "cost_usd >= 0",
            name=op.f("ck_runs_cost_usd_non_negative"),
        ),
        sa.CheckConstraint(
            "max_cost_usd IS NULL OR max_cost_usd >= 0",
            name=op.f("ck_runs_max_cost_usd_non_negative"),
        ),
        sa.CheckConstraint(
            "max_steps > 0",
            name=op.f("ck_runs_max_steps_positive"),
        ),
        sa.CheckConstraint(
            "max_tokens IS NULL OR max_tokens > 0",
            name=op.f("ck_runs_max_tokens_positive"),
        ),
        sa.CheckConstraint(
            "steps_used >= 0",
            name=op.f("ck_runs_steps_used_non_negative"),
        ),
        sa.CheckConstraint(
            "tokens_used >= 0",
            name=op.f("ck_runs_tokens_used_non_negative"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_runs_version_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["issue_id"],
            ["issues.id"],
            name=op.f("fk_runs_issue_id_issues"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["repo_snapshot_id"],
            ["repo_snapshots.id"],
            name=op.f("fk_runs_repo_snapshot_id_repo_snapshots"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_runs_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_runs")),
    )
    op.create_index("ix_runs_commit_sha", "runs", ["commit_sha"], unique=False)
    op.create_index(
        "ix_runs_state_created_at",
        "runs",
        ["state", "created_at"],
        unique=False,
    )
    op.create_table(
        "patches",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("unified_diff", sa.Text(), nullable=False),
        sa.Column("diff_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "files_changed",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "static_valid",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "static_errors",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("fail_to_pass_passed", sa.Boolean(), nullable=True),
        sa.Column("pass_to_pass_passed", sa.Boolean(), nullable=True),
        sa.Column("verification_logs", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_patches_run_id_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_patches")),
    )
    op.create_index(
        "ix_patches_run_id_created_at",
        "patches",
        ["run_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "run_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "seq >= 1",
            name=op.f("ck_run_events_seq_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_run_events_run_id_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_run_events")),
        sa.UniqueConstraint(
            "run_id",
            "seq",
            name=op.f("uq_run_events_run_id_seq"),
        ),
    )
    op.create_table(
        "run_steps",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("step_number", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("tool_name", sa.String(length=128), nullable=True),
        sa.Column("args_hash", sa.String(length=64), nullable=True),
        sa.Column("input_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("output_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "cost_usd",
            sa.Numeric(precision=10, scale=4),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('QUEUED', 'INDEXING', 'RETRIEVING', 'DIAGNOSING', "
            "'PATCHING', 'VERIFYING', 'PR_CREATED', 'FAILED', "
            "'BUDGET_EXCEEDED', 'TIMED_OUT', 'LOW_CONFIDENCE')",
            name=op.f("ck_run_steps_state_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'SUCCEEDED', 'FAILED', 'SKIPPED')",
            name=op.f("ck_run_steps_status_valid"),
        ),
        sa.CheckConstraint(
            "cost_usd >= 0",
            name=op.f("ck_run_steps_cost_usd_non_negative"),
        ),
        sa.CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name=op.f("ck_run_steps_duration_ms_non_negative"),
        ),
        sa.CheckConstraint(
            "input_tokens >= 0",
            name=op.f("ck_run_steps_input_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "output_tokens >= 0",
            name=op.f("ck_run_steps_output_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "step_number >= 1",
            name=op.f("ck_run_steps_step_number_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_run_steps_run_id_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_run_steps")),
        sa.UniqueConstraint(
            "run_id",
            "step_number",
            name=op.f("uq_run_steps_run_id_step_number"),
        ),
    )
    op.create_table(
        "pull_requests",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("repository_id", sa.UUID(), nullable=False),
        sa.Column("patch_id", sa.UUID(), nullable=True),
        sa.Column("commit_sha", sa.String(length=40), nullable=False),
        sa.Column("branch_name", sa.String(length=255), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("pr_url", sa.String(length=1024), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'OPEN'"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('OPEN', 'CLOSED', 'MERGED')",
            name=op.f("ck_pull_requests_status_valid"),
        ),
        sa.CheckConstraint(
            "pr_number > 0",
            name=op.f("ck_pull_requests_pr_number_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["patch_id"],
            ["patches.id"],
            name=op.f("fk_pull_requests_patch_id_patches"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["repository_id"],
            ["repositories.id"],
            name=op.f("fk_pull_requests_repository_id_repositories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_pull_requests_run_id_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pull_requests")),
        sa.UniqueConstraint(
            "repository_id",
            "pr_number",
            name=op.f("uq_pull_requests_repository_id_pr_number"),
        ),
    )
    op.create_index("ix_pull_requests_run_id", "pull_requests", ["run_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_pull_requests_run_id", table_name="pull_requests")
    op.drop_table("pull_requests")
    op.drop_table("run_steps")
    op.drop_table("run_events")
    op.drop_index("ix_patches_run_id_created_at", table_name="patches")
    op.drop_table("patches")
    op.drop_index("ix_runs_state_created_at", table_name="runs")
    op.drop_index("ix_runs_commit_sha", table_name="runs")
    op.drop_table("runs")
    op.drop_index("ix_repo_snapshots_repository_id_status", table_name="repo_snapshots")
    op.drop_table("repo_snapshots")
    op.drop_table("issues")
    op.drop_index("ix_webhook_deliveries_status_received_at", table_name="webhook_deliveries")
    op.drop_table("webhook_deliveries")
    op.drop_table("repositories")
    op.drop_index(
        "ix_outbox_events_unpublished",
        table_name="outbox_events",
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.drop_table("outbox_events")
    op.drop_table("eval_runs")
    # ### end Alembic commands ###

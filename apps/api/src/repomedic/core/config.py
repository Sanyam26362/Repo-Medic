"""Application and sandbox settings powered by pydantic-settings.

SECURITY INVARIANT:
`AppSettings` holds control-plane credentials and service URLs.
`SandboxSettings` holds host-side Docker SDK orchestration limits ONLY.
Neither settings object may ever be injected into untrusted sandbox containers.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    """Control-plane settings for the FastAPI API and background workers."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    service_name: str = "repomedic-api"
    app_env: Literal["development", "staging", "production", "test"] = "development"
    log_level: str = "INFO"

    database_url: str = Field(
        default="postgresql+asyncpg://repomedic:repomedic_dev_password@localhost:5432/repomedic",
        description="Async SQLAlchemy PostgreSQL connection URL.",
    )
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URL for Streams and Pub/Sub.",
    )

    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000"],
        description="Allowed CORS origins for the thin Next.js dashboard.",
    )

    otel_enabled: bool = False
    otel_service_name: str = "repomedic-api"
    otel_exporter_otlp_endpoint: str | None = Field(
        default=None,
        description="Optional OTLP/HTTP trace exporter endpoint (e.g. http://localhost:4318/v1/traces).",
    )
    readiness_timeout_seconds: float = 3.0
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = Field(default=60, ge=1)
    rate_limit_webhook_requests: int = Field(default=120, ge=1)
    rate_limit_api_write_requests: int = Field(default=60, ge=1)
    max_sse_connections_per_run: int = Field(default=10, ge=1)
    max_sse_connections_total: int = Field(default=100, ge=1)
    alert_webhook_url: str | None = Field(
        default=None,
        description=(
            "Optional HTTP(S) webhook endpoint receiving structured AlertEvent JSON payloads."
        ),
    )
    github_webhook_secret: str | None = Field(
        default=None,
        description="HMAC-SHA256 shared secret for verifying X-Hub-Signature-256 on webhooks.",
    )
    github_app_id: int | None = Field(
        default=None,
        ge=1,
        description="GitHub App numeric ID used as the RS256 JWT issuer (`iss`).",
    )
    github_app_private_key_path: str | None = Field(
        default=None,
        description="Path to the GitHub App RSA private key PEM file. Never log or expose.",
    )
    github_app_private_key_pem: str | None = Field(
        default=None,
        description="Inline GitHub App RSA private key PEM (supports \\n). Never log or expose.",
    )
    github_api_base_url: str = Field(
        default="https://api.github.com",
        description="Base URL for the GitHub REST API.",
    )
    snapshot_cache_dir: str = Field(
        default=".repomedic_snapshots",
        description="Local directory for immutable commit-pinned read-only repository snapshots.",
    )
    embedding_model: str = Field(
        default="gemini-embedding-001",
        description="Pinned embedding model identifier recorded on code_chunks rows (ADR-0002).",
    )
    gemini_api_key: str | None = Field(
        default=None,
        description="Gemini API key for embeddings and Phase 3 reasoning. Never log or expose.",
    )
    gemini_model: str = Field(
        default="gemini-2.5-flash",
        description="Default Gemini model identifier for Phase 3 agent reasoning (ADR-0002).",
    )
    xai_api_key: str | None = Field(
        default=None,
        description="xAI API key for Grok fallback reasoning. Never log or expose.",
    )
    xai_base_url: str = Field(
        default="https://api.x.ai/v1",
        description="Base URL for the xAI OpenAI-compatible chat completions API.",
    )
    xai_model: str = Field(
        default="grok-3-mini",
        description="Default xAI Grok model identifier for fallback reasoning (ADR-0002).",
    )
    max_agent_steps: int = Field(
        default=15,
        ge=1,
        description="Default maximum steps allowed per autonomous agent run (SPEC.md §4).",
    )
    max_issue_tokens: int | None = Field(
        default=120_000,
        ge=1,
        description="Default maximum cumulative LLM tokens allowed per run.",
    )
    max_issue_budget_usd: Decimal = Field(
        default=Decimal("1.0000"),
        ge=Decimal("0"),
        description="Default hard USD cost ceiling per run.",
    )
    agent_timeout_seconds: float = Field(
        default=300.0,
        gt=0.0,
        description="Default wall-clock timeout in seconds per agent run.",
    )
    min_confidence_score: float = Field(
        default=0.70,
        ge=0.0,
        le=1.0,
        description="Default minimum confidence score required to pass the Confidence Gate.",
    )


class SandboxSettings(BaseSettings):
    """Host-side Docker SDK configuration for hardened ephemeral sandbox containers.

    These values are consumed solely by the sandbox orchestrator in Phase 4+
    and are never passed as environment variables into target-repo containers.
    """

    model_config = SettingsConfigDict(
        env_prefix="SANDBOX_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    image: str = "repomedic-sandbox-python:latest"
    network_mode: Literal["none"] = "none"
    read_only_rootfs: Literal[True] = True
    cpu_quota: int = Field(default=100_000, gt=0)
    memory_limit: str = "512m"
    pids_limit: int = Field(default=128, ge=16, le=1024)
    tmpfs_size: str = "128m"
    timeout_seconds: int = Field(default=120, ge=1, le=300)


class Settings(BaseModel):
    """Composite settings container keeping app and sandbox config separated."""

    app: AppSettings = Field(default_factory=AppSettings)
    sandbox: SandboxSettings = Field(default_factory=SandboxSettings)


@lru_cache
def get_settings() -> Settings:
    """Return cached application and sandbox settings."""
    return Settings()

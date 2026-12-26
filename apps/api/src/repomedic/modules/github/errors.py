"""Typed error hierarchy for GitHub App authentication and REST API operations."""

from __future__ import annotations


class GitHubError(Exception):
    """Base exception for all GitHub App auth and REST API errors."""


class GitHubConfigurationError(GitHubError):
    """Raised when GitHub App credentials or configuration settings are missing or invalid."""


class GitHubAuthError(GitHubError):
    """Raised on authentication or authorization failures (401 or non-rate-limit 403)."""


class GitHubNotFoundError(GitHubError):
    """Raised when a requested GitHub resource does not exist (HTTP 404)."""


class GitHubConflictError(GitHubError):
    """Raised on resource conflicts or unprocessable entity errors (HTTP 409 / 422)."""


class GitHubRateLimitError(GitHubError):
    """Raised on HTTP 429 or HTTP 403 with `X-RateLimit-Remaining: 0`."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class GitHubAPIError(GitHubError):
    """Raised on unexpected or exhausted GitHub REST API and transport failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code


class PRPreconditionError(GitHubError):
    """Raised when a run or patch fails preconditions required before PR creation."""

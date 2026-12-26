"""GitHub App RS256 JWT generation, installation token caching, and secret redaction."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import BaseModel, ConfigDict, Field, field_validator

from repomedic.core.config import AppSettings
from repomedic.core.logging import get_logger
from repomedic.modules.github.errors import (
    GitHubAPIError,
    GitHubAuthError,
    GitHubConfigurationError,
    GitHubNotFoundError,
    GitHubRateLimitError,
)

logger = get_logger(__name__)

GITHUB_API_VERSION: str = "2022-11-28"
GITHUB_ACCEPT_HEADER: str = "application/vnd.github+json"
GITHUB_USER_AGENT: str = "RepoMedic"
DEFAULT_JWT_TTL_SECONDS: int = 540
DEFAULT_JWT_CLOCK_SKEW_SECONDS: int = 60
DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS: int = 120


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _ensure_utc(value: datetime, *, field_name: str = "datetime") -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(UTC)


def get_header_ci(headers: Mapping[str, str], name: str) -> str | None:
    """Case-insensitive lookup helper for HTTP response headers."""
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


def redact_secret(text: str, *secrets: str) -> str:
    """Replace all non-empty occurrences of sensitive values with `[REDACTED]`."""
    redacted = text
    candidates: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        candidates.add(secret)
        stripped = secret.strip()
        if stripped:
            candidates.add(stripped)
    for candidate in sorted(candidates, key=len, reverse=True):
        redacted = redacted.replace(candidate, "[REDACTED]")
    return redacted


def parse_github_datetime(value: str) -> datetime:
    """Parse an ISO-8601 GitHub timestamp (including trailing `Z`) into UTC."""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    parsed = datetime.fromisoformat(normalized)
    return _ensure_utc(parsed, field_name="expires_at")


def parse_retry_after_seconds(
    headers: Mapping[str, str],
    *,
    now: datetime | None = None,
) -> float | None:
    """Extract retry delay seconds from `Retry-After` or `X-RateLimit-Reset` headers."""
    raw_retry_after = get_header_ci(headers, "Retry-After")
    if raw_retry_after is not None:
        cleaned = raw_retry_after.strip()
        if cleaned:
            try:
                seconds = float(cleaned)
            except ValueError:
                try:
                    retry_dt = parsedate_to_datetime(cleaned)
                    ref_now = _ensure_utc(now, field_name="now") if now is not None else _utc_now()
                    if retry_dt.tzinfo is None:
                        retry_dt = retry_dt.replace(tzinfo=UTC)
                    return max(0.0, (retry_dt.astimezone(UTC) - ref_now).total_seconds())
                except (TypeError, ValueError):
                    pass
            else:
                if seconds >= 0.0:
                    return seconds

    raw_reset = get_header_ci(headers, "X-RateLimit-Reset")
    if raw_reset is not None:
        cleaned_reset = raw_reset.strip()
        if cleaned_reset:
            try:
                reset_epoch = float(cleaned_reset)
            except ValueError:
                return None
            ref_now = _ensure_utc(now, field_name="now") if now is not None else _utc_now()
            return max(0.0, reset_epoch - ref_now.timestamp())

    return None


def is_rate_limit_response(status_code: int, headers: Mapping[str, str]) -> bool:
    """Return True if an HTTP response signals GitHub primary or secondary rate limiting."""
    if status_code == 429:
        return True
    if status_code == 403:
        remaining = get_header_ci(headers, "X-RateLimit-Remaining")
        if remaining is not None and remaining.strip() == "0":
            return True
        retry_after = get_header_ci(headers, "Retry-After")
        if retry_after is not None and retry_after.strip():
            return True
    return False


def _validate_api_base_url(api_base_url: str) -> str:
    cleaned = api_base_url.strip().rstrip("/")
    if not cleaned or not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise GitHubConfigurationError(
            "github_api_base_url must be a non-empty http:// or https:// URL"
        )
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise GitHubConfigurationError(
            "github_api_base_url must not contain whitespace or control characters"
        )
    return cleaned


def _validate_app_id(app_id: int) -> int:
    if isinstance(app_id, bool) or not isinstance(app_id, int) or app_id < 1:
        raise GitHubConfigurationError("github_app_id must be a positive integer")
    return app_id


def _load_rsa_private_key(private_key_pem: str) -> RSAPrivateKey:
    """Validate and parse an unencrypted RSA private key PEM without leaking key bytes."""
    if not isinstance(private_key_pem, str) or not private_key_pem.strip():
        raise GitHubConfigurationError("GitHub App RSA private key PEM is empty")
    try:
        loaded = load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise GitHubConfigurationError("Invalid GitHub App RSA private key PEM") from None
    if not isinstance(loaded, RSAPrivateKey):
        raise GitHubConfigurationError("GitHub App private key must be an RSA private key")
    return loaded


def load_github_app_private_key(settings: AppSettings) -> str:
    """Load and validate the GitHub App RSA private key PEM from `AppSettings`.

    Precedence:
    1. `settings.github_app_private_key_pem` (if non-empty; literal `\\n` normalized to newlines).
    2. `settings.github_app_private_key_path` (UTF-8 file contents).
    """
    raw_inline = settings.github_app_private_key_pem
    if raw_inline is not None and raw_inline.strip():
        normalized = raw_inline.strip().replace("\r\n", "\n").replace("\\n", "\n")
        _load_rsa_private_key(normalized)
        return normalized if normalized.endswith("\n") else f"{normalized}\n"

    raw_path = settings.github_app_private_key_path
    if raw_path is not None and raw_path.strip():
        key_path = Path(raw_path.strip())
        try:
            content = key_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise GitHubConfigurationError(
                "Failed to read GitHub App private key file from configured path"
            ) from None
        normalized = content.strip().replace("\r\n", "\n")
        _load_rsa_private_key(normalized)
        return normalized if normalized.endswith("\n") else f"{normalized}\n"

    raise GitHubConfigurationError(
        "GitHub App private key is not configured: set github_app_private_key_pem "
        "or github_app_private_key_path"
    )


def generate_app_jwt(
    app_id: int,
    private_key_pem: str,
    *,
    now: datetime | None = None,
    ttl_seconds: int = DEFAULT_JWT_TTL_SECONDS,
    clock_skew_seconds: int = DEFAULT_JWT_CLOCK_SKEW_SECONDS,
) -> str:
    """Generate a short-lived RS256 GitHub App JWT (`iss`, backdated `iat`, bounded `exp`)."""
    validated_app_id = _validate_app_id(app_id)
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or not (1 <= ttl_seconds <= 600)
    ):
        raise GitHubConfigurationError("ttl_seconds must be an integer between 1 and 600")
    if (
        isinstance(clock_skew_seconds, bool)
        or not isinstance(clock_skew_seconds, int)
        or not (0 <= clock_skew_seconds <= 600)
    ):
        raise GitHubConfigurationError("clock_skew_seconds must be an integer between 0 and 600")

    rsa_key = _load_rsa_private_key(private_key_pem)
    current = _ensure_utc(now, field_name="now") if now is not None else _utc_now()
    ts = int(current.timestamp())
    payload = {
        "iat": ts - clock_skew_seconds,
        "exp": ts + ttl_seconds,
        "iss": str(validated_app_id),
    }
    try:
        token = jwt.encode(payload, rsa_key, algorithm="RS256")
    except Exception:
        raise GitHubConfigurationError("Failed to sign GitHub App RS256 JWT") from None
    return token


class InstallationToken(BaseModel):
    """Short-lived GitHub App installation access token with redacted string output."""

    model_config = ConfigDict(frozen=True)

    installation_id: int = Field(ge=1)
    token: str = Field(min_length=1)
    expires_at: datetime
    permissions: dict[str, str] = Field(default_factory=dict)

    @field_validator("expires_at")
    @classmethod
    def _validate_utc(cls, value: datetime) -> datetime:
        return _ensure_utc(value, field_name="expires_at")

    def __repr__(self) -> str:
        return (
            f"InstallationToken(installation_id={self.installation_id}, "
            f"token='[REDACTED]', expires_at={self.expires_at.isoformat()!r})"
        )

    def __str__(self) -> str:
        return repr(self)


class InstallationTokenManager:
    """Thread-safe async cache and minter for GitHub App installation tokens."""

    def __init__(
        self,
        *,
        app_id: int,
        private_key_pem: str,
        api_base_url: str = "https://api.github.com",
        refresh_margin_seconds: int = DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS,
        jwt_ttl_seconds: int = DEFAULT_JWT_TTL_SECONDS,
        jwt_clock_skew_seconds: int = DEFAULT_JWT_CLOCK_SKEW_SECONDS,
        timeout_seconds: float = 30.0,
        clock: Callable[[], datetime] = _utc_now,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._app_id = _validate_app_id(app_id)
        _load_rsa_private_key(private_key_pem)
        self._private_key_pem = private_key_pem
        self._api_base_url = _validate_api_base_url(api_base_url)
        if refresh_margin_seconds < 0:
            raise GitHubConfigurationError("refresh_margin_seconds must be non-negative")
        self._refresh_margin_seconds = refresh_margin_seconds
        self._jwt_ttl_seconds = jwt_ttl_seconds
        self._jwt_clock_skew_seconds = jwt_clock_skew_seconds
        self._clock = clock
        self._cache: dict[int, InstallationToken] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.AsyncClient(transport=transport, timeout=timeout_seconds)
            self._owns_client = True

    def __repr__(self) -> str:
        return (
            f"InstallationTokenManager(app_id={self._app_id}, "
            f"api_base_url={self._api_base_url!r})"
        )

    def _get_lock(self, installation_id: int) -> asyncio.Lock:
        lock = self._locks.get(installation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[installation_id] = lock
        return lock

    def _now(self) -> datetime:
        return _ensure_utc(self._clock(), field_name="clock()")

    def _is_usable(self, token: InstallationToken, now: datetime) -> bool:
        return now < token.expires_at - timedelta(seconds=self._refresh_margin_seconds)

    async def aclose(self) -> None:
        """Close the underlying `httpx.AsyncClient` if owned by this manager."""
        if self._owns_client:
            await self._client.aclose()

    async def invalidate(self, installation_id: int) -> None:
        """Evict any cached token for `installation_id`."""
        lock = self._get_lock(installation_id)
        async with lock:
            self._cache.pop(installation_id, None)

    async def get_token(
        self,
        installation_id: int,
        *,
        force_refresh: bool = False,
    ) -> InstallationToken:
        """Return a valid cached installation token or mint a new one under a per-ID lock."""
        if (
            isinstance(installation_id, bool)
            or not isinstance(installation_id, int)
            or installation_id < 1
        ):
            raise ValueError("installation_id must be a positive integer")

        lock = self._get_lock(installation_id)
        async with lock:
            now = self._now()
            if not force_refresh:
                cached = self._cache.get(installation_id)
                if cached is not None and self._is_usable(cached, now):
                    return cached

            fresh = await self._mint_token(installation_id, now=now)
            self._cache[installation_id] = fresh
            return fresh

    async def _mint_token(self, installation_id: int, *, now: datetime) -> InstallationToken:
        app_jwt = generate_app_jwt(
            self._app_id,
            self._private_key_pem,
            now=now,
            ttl_seconds=self._jwt_ttl_seconds,
            clock_skew_seconds=self._jwt_clock_skew_seconds,
        )
        url = f"{self._api_base_url}/app/installations/{installation_id}/access_tokens"
        headers = {
            "Accept": GITHUB_ACCEPT_HEADER,
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": GITHUB_USER_AGENT,
            "Authorization": f"Bearer {app_jwt}",
        }
        try:
            response = await self._client.post(url, headers=headers)
        except httpx.TransportError as exc:
            detail = redact_secret(f"{type(exc).__name__}: {exc}", app_jwt)
            raise GitHubAPIError(
                f"GitHub token mint transport failed for installation {installation_id}: {detail}"
            ) from None

        if response.status_code in (200, 201):
            try:
                data: object = response.json()
            except ValueError:
                raise GitHubAPIError(
                    f"GitHub token mint returned invalid JSON (HTTP {response.status_code})",
                    status_code=response.status_code,
                ) from None
            if not isinstance(data, dict):
                raise GitHubAPIError(
                    "GitHub token mint response must be a JSON object",
                    status_code=response.status_code,
                )
            raw_token = data.get("token")
            raw_expires = data.get("expires_at")
            if not isinstance(raw_token, str) or not raw_token.strip():
                raise GitHubAPIError(
                    "GitHub token mint response missing non-empty 'token'",
                    status_code=response.status_code,
                )
            if not isinstance(raw_expires, str) or not raw_expires.strip():
                raise GitHubAPIError(
                    "GitHub token mint response missing 'expires_at'",
                    status_code=response.status_code,
                )
            try:
                expires_at = parse_github_datetime(raw_expires)
            except ValueError:
                raise GitHubAPIError(
                    "GitHub token mint response contains invalid 'expires_at'",
                    status_code=response.status_code,
                ) from None

            raw_permissions = data.get("permissions")
            permissions: dict[str, str] = {}
            if isinstance(raw_permissions, Mapping):
                for key, val in raw_permissions.items():
                    if isinstance(key, str) and isinstance(val, str):
                        permissions[key] = val

            logger.info(
                "github.installation_token.minted",
                installation_id=installation_id,
                expires_at=expires_at.isoformat(),
            )
            return InstallationToken(
                installation_id=installation_id,
                token=raw_token,
                expires_at=expires_at,
                permissions=permissions,
            )

        body_preview = redact_secret(response.text, app_jwt)[:300]
        if is_rate_limit_response(response.status_code, response.headers):
            retry_after = parse_retry_after_seconds(response.headers, now=now)
            raise GitHubRateLimitError(
                f"GitHub rate limit hit while minting token (HTTP {response.status_code}): "
                f"{body_preview}",
                retry_after_seconds=retry_after,
            )
        if response.status_code in (401, 403):
            raise GitHubAuthError(
                f"GitHub token mint authentication failed (HTTP {response.status_code}): "
                f"{body_preview}"
            )
        if response.status_code == 404:
            raise GitHubNotFoundError(
                f"GitHub installation {installation_id} not found (HTTP 404): {body_preview}"
            )
        raise GitHubAPIError(
            f"GitHub token mint failed (HTTP {response.status_code}): {body_preview}",
            status_code=response.status_code,
        )

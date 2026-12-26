"""Fixed-window API rate limiter (Redis Lua + in-memory fallback) and SSE slot cap."""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

from redis.asyncio import Redis

from repomedic.core.logging import get_logger

logger = get_logger(__name__)

_FIXED_WINDOW_LUA: str = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """Outcome of checking a single rate-limit bucket."""

    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class FixedWindowRateLimiter:
    """Atomic Redis Lua fixed-window limiter with in-memory fallback and fail-open errors."""

    def __init__(
        self,
        *,
        redis_client: Redis | None = None,
        clock: Callable[[], float] = time.monotonic,
        key_prefix: str = "ratelimit",
    ) -> None:
        self._redis = redis_client
        self._clock = clock
        self._key_prefix = key_prefix
        self._buckets: dict[str, tuple[int, float]] = {}

    def bind_redis(self, redis_client: Redis | None) -> None:
        """Attach or detach the active async Redis client (used by FastAPI lifespan)."""
        self._redis = redis_client

    def _check_in_memory(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        now = self._clock()
        count, expires_at = self._buckets.get(key, (0, 0.0))
        if now >= expires_at:
            count = 0
            expires_at = now + float(window_seconds)

        count += 1
        self._buckets[key] = (count, expires_at)
        remaining_secs = max(0.0, expires_at - now)
        if count <= limit:
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=max(0, limit - count),
                retry_after_seconds=0,
            )
        return RateLimitDecision(
            allowed=False,
            limit=limit,
            remaining=0,
            retry_after_seconds=max(1, math.ceil(remaining_secs)),
        )

    async def check(
        self,
        bucket: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        """Evaluate and increment a rate-limit bucket atomically."""
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")
        if window_seconds < 1:
            raise ValueError(f"window_seconds must be >= 1, got {window_seconds}")

        key = f"{self._key_prefix}:{bucket}"
        if self._redis is None:
            return self._check_in_memory(key, limit=limit, window_seconds=window_seconds)

        window_ms = window_seconds * 1000
        try:
            raw_result = await self._redis.eval(
                _FIXED_WINDOW_LUA,
                1,
                key,
                str(window_ms),
            )
            count_raw, ttl_ms_raw = cast(tuple[int | str, int | str], raw_result)
            count = int(count_raw)
            ttl_ms = max(0, int(ttl_ms_raw))
        except Exception as exc:  # noqa: BLE001 - fail open on transient Redis outage
            logger.warning(
                "rate_limit.redis_unavailable",
                bucket=bucket,
                error=f"{type(exc).__name__}: {exc}",
            )
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=limit,
                retry_after_seconds=0,
            )

        if count <= limit:
            return RateLimitDecision(
                allowed=True,
                limit=limit,
                remaining=max(0, limit - count),
                retry_after_seconds=0,
            )
        retry_after = max(1, math.ceil(ttl_ms / 1000.0))
        return RateLimitDecision(
            allowed=False,
            limit=limit,
            remaining=0,
            retry_after_seconds=retry_after,
        )


class SSEConnectionLimiter:
    """In-process per-run and global concurrent SSE connection slot tracker."""

    def __init__(
        self,
        *,
        max_per_run: int = 10,
        max_total: int = 100,
    ) -> None:
        if max_per_run < 1:
            raise ValueError(f"max_per_run must be >= 1, got {max_per_run}")
        if max_total < 1:
            raise ValueError(f"max_total must be >= 1, got {max_total}")
        self._max_per_run = max_per_run
        self._max_total = max_total
        self._total = 0
        self._per_run: dict[uuid.UUID, int] = {}
        self._lock = asyncio.Lock()

    @property
    def active_total(self) -> int:
        return self._total

    def active_for_run(self, run_id: uuid.UUID) -> int:
        return self._per_run.get(run_id, 0)

    async def acquire(self, run_id: uuid.UUID) -> bool:
        """Reserve a concurrent SSE slot for `run_id`, returning False if a cap is reached."""
        async with self._lock:
            if self._total >= self._max_total:
                return False
            current_run = self._per_run.get(run_id, 0)
            if current_run >= self._max_per_run:
                return False
            self._total += 1
            self._per_run[run_id] = current_run + 1
            return True

    async def release(self, run_id: uuid.UUID) -> None:
        """Release a previously acquired SSE slot safely (idempotent floor at 0)."""
        async with self._lock:
            if self._total > 0:
                self._total -= 1
            current_run = self._per_run.get(run_id, 0)
            if current_run <= 1:
                self._per_run.pop(run_id, None)
            else:
                self._per_run[run_id] = current_run - 1

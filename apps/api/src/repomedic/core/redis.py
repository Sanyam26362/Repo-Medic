"""Async Redis client factory and health check helper."""

from __future__ import annotations

import asyncio

from redis.asyncio import Redis

from repomedic.core.db import ComponentHealth


def create_redis_client(redis_url: str) -> Redis:
    """Create an async Redis client configured with UTF-8 string decoding."""
    return Redis.from_url(redis_url, encoding="utf-8", decode_responses=True)


async def check_redis_health(
    client: Redis,
    timeout_seconds: float = 3.0,
) -> ComponentHealth:
    """Verify Redis connectivity with PING."""
    try:
        async with asyncio.timeout(timeout_seconds):
            pong = await client.ping()
    except Exception as exc:  # noqa: BLE001 - health check must report any failure
        return ComponentHealth(
            status="degraded",
            detail=f"{type(exc).__name__}: {exc}",
        )

    if not pong:
        return ComponentHealth(status="degraded", detail="Redis PING returned falsy response")

    return ComponentHealth(status="ok")

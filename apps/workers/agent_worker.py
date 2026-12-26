"""Phase 0 stub for the RepoMedic agent worker.

Verifies shared `repomedic` package imports, structured JSON logging, and
PostgreSQL/Redis connectivity. State machine & Redis Streams execution belong to Phase 1+.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal

from repomedic.core.config import get_settings
from repomedic.core.db import check_postgres_health, create_db_engine
from repomedic.core.logging import configure_logging, get_logger
from repomedic.core.redis import check_redis_health, create_redis_client


async def run(check_only: bool) -> int:
    """Verify dependencies and optionally idle until termination signal."""
    settings = get_settings()
    configure_logging(log_level=settings.app.log_level, service_name="repomedic-agent-worker")
    logger = get_logger(__name__)

    engine = create_db_engine(settings.app.database_url)
    redis_client = create_redis_client(settings.app.redis_url)

    try:
        timeout = settings.app.readiness_timeout_seconds
        pg_health, redis_health = await asyncio.gather(
            check_postgres_health(engine, timeout_seconds=timeout),
            check_redis_health(redis_client, timeout_seconds=timeout),
        )
        all_ok = pg_health.status == "ok" and redis_health.status == "ok"
        logger.info(
            "worker_dependency_check",
            worker="agent",
            postgres=pg_health.model_dump(),
            redis=redis_health.model_dump(),
            ready=all_ok,
        )

        if check_only:
            return 0 if all_ok else 1

        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Windows event loops do not support add_signal_handler for all signals.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop_event.set)

        logger.info("worker_stub_idle", worker="agent", phase="0")
        await stop_event.wait()
        return 0
    finally:
        await redis_client.aclose()
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="RepoMedic agent worker (Phase 0 stub)")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run a one-shot Postgres/Redis connectivity check and exit.",
    )
    args = parser.parse_args()
    return asyncio.run(run(check_only=args.check))


if __name__ == "__main__":
    raise SystemExit(main())

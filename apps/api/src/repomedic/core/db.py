"""Async SQLAlchemy 2.0 engine management and PostgreSQL health check helper."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from enum import StrEnum
from typing import Literal

from fastapi import Request
from pydantic import BaseModel
from sqlalchemy import MetaData, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base for SQLAlchemy 2.0 ORM models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def enum_check_sql(column: str, enum_cls: type[StrEnum]) -> str:
    """Build a PostgreSQL IN (...) CHECK expression from a StrEnum."""
    values = ", ".join(f"'{member.value}'" for member in enum_cls)
    return f"{column} IN ({values})"


class ComponentHealth(BaseModel):
    """Readiness result for a backing infrastructure component."""

    status: Literal["ok", "degraded"]
    detail: str | None = None
    pgvector_enabled: bool | None = None


def create_db_engine(database_url: str) -> AsyncEngine:
    """Create an async SQLAlchemy engine for PostgreSQL."""
    return create_async_engine(database_url, pool_pre_ping=True, future=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory bound to the given engine."""
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding an async SQLAlchemy session from app state."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        yield session


async def check_postgres_health(
    engine: AsyncEngine,
    timeout_seconds: float = 3.0,
) -> ComponentHealth:
    """Verify PostgreSQL connectivity and presence of the pgvector extension."""
    try:
        async with asyncio.timeout(timeout_seconds), engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            ext_result = await conn.execute(
                text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            )
            has_pgvector = ext_result.scalar() == 1
    except Exception as exc:  # noqa: BLE001 - health check must report any failure
        return ComponentHealth(
            status="degraded",
            detail=f"{type(exc).__name__}: {exc}",
            pgvector_enabled=False,
        )

    if not has_pgvector:
        return ComponentHealth(
            status="degraded",
            detail="pgvector extension is not installed",
            pgvector_enabled=False,
        )

    return ComponentHealth(status="ok", pgvector_enabled=True)

"""Postgres connection helpers used by every service.

Each service has its own tables (users, groups, votes, …) but they all
talk to the same Postgres container. pool_pre_ping checks that a connection
is still alive before using it (containers restart).
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Parent class for all SQLAlchemy models (User, Group, Vote, …)."""

    pass


def make_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def create_tables(engine: AsyncEngine, metadata) -> None:
    """Create this service's tables. Retry because Postgres may still be starting."""
    last_error: Exception | None = None
    for attempt in range(12):
        try:
            async with engine.begin() as conn:
                await conn.run_sync(metadata.create_all)
            return
        except Exception as exc:  # noqa: BLE001 - startup retry against Postgres
            last_error = exc
            logger.warning("Database not ready (attempt %s/12): %s", attempt + 1, exc)
            await asyncio.sleep(1)
    raise RuntimeError("Could not create tables") from last_error

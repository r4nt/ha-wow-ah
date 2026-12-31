"""Dual-role PostgreSQL async connection pools (ingestor vs read-only agent)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import Settings


class DualRolePools:
    """Manages two isolated psycopg3 connection pools with distinct Postgres roles."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.ingestor: AsyncConnectionPool[AsyncConnection[DictRow]] | None = None
        self.agent: AsyncConnectionPool[AsyncConnection[DictRow]] | None = None

    async def open(self) -> None:
        self.ingestor = AsyncConnectionPool(
            conninfo=self._settings.ingestor_dsn,
            min_size=1,
            max_size=6,
            connection_class=AsyncConnection[DictRow],
            kwargs={"row_factory": dict_row},
            check=AsyncConnectionPool.check_connection,
            open=False,
        )
        self.agent = AsyncConnectionPool(
            conninfo=self._settings.agent_dsn,
            min_size=1,
            max_size=6,
            connection_class=AsyncConnection[DictRow],
            kwargs={"row_factory": dict_row},
            check=AsyncConnectionPool.check_connection,
            open=False,
        )
        await self.ingestor.open(wait=True, timeout=30.0)
        await self.agent.open(wait=True, timeout=30.0)

    async def close(self) -> None:
        if self.agent is not None:
            await self.agent.close()
        if self.ingestor is not None:
            await self.ingestor.close()

    @asynccontextmanager
    async def ingestor_conn(self) -> AsyncIterator[AsyncConnection[DictRow]]:
        if self.ingestor is None:
            raise RuntimeError("Ingestor pool is not initialized")
        async with self.ingestor.connection() as conn:
            yield conn

    @asynccontextmanager
    async def agent_conn(self) -> AsyncIterator[AsyncConnection[DictRow]]:
        if self.agent is None:
            raise RuntimeError("Agent pool is not initialized")
        async with self.agent.connection() as conn:
            yield conn

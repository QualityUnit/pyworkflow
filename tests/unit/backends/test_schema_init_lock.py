"""
Unit tests for serialized, skip-when-current schema init (issue #813).

Concurrent worker starts used to run the full CREATE ... IF NOT EXISTS sweep
in parallel, which deadlocked Citus. connect() now reads schema_versions first
(the single source of truth) and only runs DDL under a database-wide
advisory lock when it is behind.
"""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("asyncpg")

from pyworkflow.storage.citus import CitusStorageBackend
from pyworkflow.storage.migrations.base import get_global_registry
from pyworkflow.storage.postgres import (
    SCHEMA_INIT_LOCK_KEY,
    PostgresStorageBackend,
)

LATEST = get_global_registry().get_latest_version()


def _backend_with_pool(
    cls: type[PostgresStorageBackend], conn: AsyncMock
) -> PostgresStorageBackend:
    backend = cls(dsn="postgresql://test@localhost/test")
    pool = MagicMock()

    @asynccontextmanager
    async def acquire():
        yield conn

    pool.acquire = acquire
    backend._pool = pool
    backend._get_pool = AsyncMock(return_value=pool)
    return backend


def _lock_conn(fetchval_results: list) -> MagicMock:
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=fetchval_results)
    conn.close = AsyncMock()

    @asynccontextmanager
    async def transaction():
        yield

    conn.transaction = transaction
    return conn


class TestSkipWhenCurrent:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("cls", [PostgresStorageBackend, CitusStorageBackend])
    async def test_current_schema_issues_no_ddl(self, cls):
        """Schema current: no lock connection, no DDL, no _initialize_schema()."""
        conn = AsyncMock()
        # schema_versions exists, version = latest
        conn.fetchval = AsyncMock(side_effect=[True, LATEST])
        backend = _backend_with_pool(cls, conn)
        backend._initialize_schema = AsyncMock()

        with patch("asyncpg.connect", new=AsyncMock()) as connect:
            await backend._ensure_schema()

        backend._initialize_schema.assert_not_called()
        connect.assert_not_called()
        conn.execute.assert_not_called()
        for call in conn.fetchval.call_args_list:
            assert call.args[0].lstrip().upper().startswith("SELECT")

    @pytest.mark.asyncio
    async def test_connect_skips_ddl_when_current(self):
        """connect() goes through the version check, not straight to DDL."""
        conn = AsyncMock()
        conn.fetchval = AsyncMock(side_effect=[True, LATEST])
        backend = _backend_with_pool(PostgresStorageBackend, conn)
        backend._pool_loop_id = None
        backend._initialize_schema = AsyncMock()

        pool = backend._pool
        with (
            patch("asyncpg.create_pool", new=AsyncMock(return_value=pool)),
            patch("pyworkflow.storage.config.is_schema_ensured", return_value=False),
        ):
            backend._pool = None
            await backend.connect()

        backend._initialize_schema.assert_not_called()
        assert backend._initialized is True


class TestRunsUnderLockWhenStale:
    @pytest.mark.asyncio
    async def test_fresh_database_runs_init_under_lock(self):
        """No schema_versions table (fresh DB): init runs, inside the lock."""
        conn = AsyncMock()
        conn.fetchval = AsyncMock(return_value=False)
        backend = _backend_with_pool(PostgresStorageBackend, conn)

        lock_conn = _lock_conn([False])  # still fresh after acquiring the lock
        order: list[str] = []
        lock_conn.execute.side_effect = lambda sql, *_args, **_kwargs: order.append(sql)

        async def init():
            order.append("INIT")

        backend._initialize_schema = AsyncMock(side_effect=init)

        with patch("asyncpg.connect", new=AsyncMock(return_value=lock_conn)):
            await backend._ensure_schema()

        backend._initialize_schema.assert_awaited_once()
        lock_idx = order.index("SELECT pg_advisory_xact_lock($1)")
        assert lock_idx < order.index("INIT")
        lock_call = [c for c in lock_conn.execute.call_args_list if "advisory" in c.args[0]][0]
        assert lock_call.args[1] == SCHEMA_INIT_LOCK_KEY
        lock_conn.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_old_migration_version_runs_init(self):
        """A release that adds a migration: existing DB is behind, init runs."""
        conn = AsyncMock()
        conn.fetchval = AsyncMock(side_effect=[True, LATEST - 1])
        backend = _backend_with_pool(PostgresStorageBackend, conn)
        backend._initialize_schema = AsyncMock()
        lock_conn = _lock_conn([True, LATEST - 1])

        with patch("asyncpg.connect", new=AsyncMock(return_value=lock_conn)):
            await backend._ensure_schema()

        backend._initialize_schema.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_recheck_under_lock_skips_init(self):
        """Another process finished init while we waited: do not repeat it."""
        conn = AsyncMock()
        conn.fetchval = AsyncMock(return_value=False)
        backend = _backend_with_pool(PostgresStorageBackend, conn)
        backend._initialize_schema = AsyncMock()
        lock_conn = _lock_conn([True, LATEST])

        with patch("asyncpg.connect", new=AsyncMock(return_value=lock_conn)):
            await backend._ensure_schema()

        backend._initialize_schema.assert_not_called()
        lock_conn.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lock_connection_closed_when_init_fails(self):
        conn = AsyncMock()
        conn.fetchval = AsyncMock(return_value=False)
        backend = _backend_with_pool(PostgresStorageBackend, conn)
        backend._initialize_schema = AsyncMock(side_effect=RuntimeError("boom"))
        lock_conn = _lock_conn([False])

        with (
            patch("asyncpg.connect", new=AsyncMock(return_value=lock_conn)),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await backend._ensure_schema()

        lock_conn.close.assert_awaited_once()


class TestVersionIsSourceOfTruth:
    @pytest.mark.asyncio
    async def test_newer_version_counts_as_current(self):
        """A DB migrated by a newer release must not make older workers run DDL."""
        conn = AsyncMock()
        conn.fetchval = AsyncMock(side_effect=[True, LATEST + 1])
        assert await PostgresStorageBackend()._schema_is_current(conn) is True

    @pytest.mark.asyncio
    async def test_check_is_one_table_lookup_and_one_version_read(self):
        conn = AsyncMock()
        conn.fetchval = AsyncMock(side_effect=[True, LATEST])
        assert await CitusStorageBackend()._schema_is_current(conn) is True
        sqls = [c.args[0] for c in conn.fetchval.call_args_list]
        assert sqls == [
            "SELECT to_regclass('schema_versions') IS NOT NULL",
            "SELECT COALESCE(MAX(version), 0) FROM schema_versions",
        ]

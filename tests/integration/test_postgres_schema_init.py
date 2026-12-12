"""
Concurrent schema init against a real PostgreSQL / Citus server (issue #813).

Skipped unless a DSN is provided. Each test drops the pyworkflow tables in
that database first, so point it at a scratch database:

    PYWORKFLOW_TEST_POSTGRES_DSN=postgresql://pyworkflow:pyworkflow@localhost:5432/pyworkflow
    PYWORKFLOW_TEST_CITUS_DSN=postgresql://postgres:postgres@localhost:5433/postgres
"""

import asyncio
import os

import pytest

asyncpg = pytest.importorskip("asyncpg")

from pyworkflow.storage.citus import CitusStorageBackend
from pyworkflow.storage.config import reset_schema_ensured
from pyworkflow.storage.migrations.base import get_global_registry
from pyworkflow.storage.postgres import PostgresStorageBackend

CONCURRENT_WORKERS = 12  # the 2026-12-07 KEDA scale-out size
LATEST = get_global_registry().get_latest_version()

TARGETS = [
    pytest.param(
        PostgresStorageBackend,
        os.getenv("PYWORKFLOW_TEST_POSTGRES_DSN"),
        id="postgres",
        marks=pytest.mark.skipif(
            not os.getenv("PYWORKFLOW_TEST_POSTGRES_DSN"),
            reason="PYWORKFLOW_TEST_POSTGRES_DSN not set",
        ),
    ),
    pytest.param(
        CitusStorageBackend,
        os.getenv("PYWORKFLOW_TEST_CITUS_DSN"),
        id="citus",
        marks=pytest.mark.skipif(
            not os.getenv("PYWORKFLOW_TEST_CITUS_DSN"),
            reason="PYWORKFLOW_TEST_CITUS_DSN not set",
        ),
    ),
]


PYWORKFLOW_TABLES = (
    "workflow_runs",
    "events",
    "steps",
    "hooks",
    "schedules",
    "cancellation_flags",
    "checkpoints",
    "streams",
    "signals",
    "stream_subscriptions",
    "scheduled_signals",
    "signal_acknowledgments",
    "schema_versions",
)


async def _drop_schema(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        for table in PYWORKFLOW_TABLES:
            await conn.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
    finally:
        await conn.close()


@pytest.fixture
def init_calls(monkeypatch):
    """Count real _initialize_schema() runs (the DDL sweep) across all backends."""
    calls: list[str] = []
    reset_schema_ensured()

    def install(cls: type[PostgresStorageBackend]) -> list[str]:
        original = cls._initialize_schema

        async def counting(self):
            calls.append(cls.__name__)
            await original(self)

        monkeypatch.setattr(cls, "_initialize_schema", counting)
        return calls

    yield install
    reset_schema_ensured()


async def _connect_many(cls, dsn: str, n: int) -> None:
    backends = [cls(dsn=dsn, min_pool_size=1, max_pool_size=2) for _ in range(n)]
    try:
        await asyncio.gather(*(b.connect() for b in backends))
    finally:
        await asyncio.gather(*(b.disconnect() for b in backends), return_exceptions=True)


async def _is_current(cls, dsn: str) -> bool:
    backend = cls(dsn=dsn, min_pool_size=1, max_pool_size=1)
    backend._pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    try:
        async with backend._pool.acquire() as conn:
            return await backend._schema_is_current(conn)
    finally:
        await backend._pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "dsn"), TARGETS)
async def test_concurrent_fresh_init_runs_ddl_once(cls, dsn, init_calls):
    """12 workers start at once on an empty database: one runs DDL, all succeed."""
    await _drop_schema(dsn)
    calls = init_calls(cls)

    await _connect_many(cls, dsn, CONCURRENT_WORKERS)

    assert len(calls) == 1
    assert await _is_current(cls, dsn)
    conn = await asyncpg.connect(dsn)
    try:
        versions = await conn.fetch("SELECT version FROM schema_versions ORDER BY version")
        assert [r["version"] for r in versions] == list(range(1, LATEST + 1))
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "dsn"), TARGETS)
async def test_concurrent_start_on_current_schema_issues_no_ddl(cls, dsn, init_calls):
    await _drop_schema(dsn)
    await _connect_many(cls, dsn, 1)
    calls = init_calls(cls)

    await _connect_many(cls, dsn, CONCURRENT_WORKERS)

    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "dsn"), TARGETS)
async def test_upgrade_with_pending_migrations_applies_them(cls, dsn, init_calls):
    """A release that adds migrations: 12 workers start, they are applied exactly once.

    Simulated by rolling the database back to v6 (drop the column v7 adds and
    the v7/v8 schema_versions rows).
    """
    await _drop_schema(dsn)
    await _connect_many(cls, dsn, 1)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("ALTER TABLE stream_subscriptions DROP COLUMN result")
        await conn.execute("DELETE FROM schema_versions WHERE version > 6")
    finally:
        await conn.close()
    calls = init_calls(cls)

    await _connect_many(cls, dsn, CONCURRENT_WORKERS)

    assert len(calls) == 1
    conn = await asyncpg.connect(dsn)
    try:
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'stream_subscriptions' AND column_name = 'result'"
        )
        assert await conn.fetchval("SELECT MAX(version) FROM schema_versions") == LATEST
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "dsn"), TARGETS)
async def test_baseline_on_complete_schema_issues_no_ddl(cls, dsn, init_calls):
    """The v8 rollout on a database that already has every table (FlowHunt prod).

    The baseline migration is applied once and only checks the catalog: an
    event trigger records every DDL command and none may run.
    """
    await _drop_schema(dsn)
    await _connect_many(cls, dsn, 1)
    conn = await asyncpg.connect(dsn)
    try:
        if not await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            pytest.skip("event triggers need a superuser")
        await conn.execute("DELETE FROM schema_versions WHERE version = 8")
        await conn.execute("CREATE TABLE IF NOT EXISTS _test_ddl_log (tag TEXT)")
        await conn.execute("TRUNCATE _test_ddl_log")
        await conn.execute(
            """
            CREATE OR REPLACE FUNCTION _test_log_ddl() RETURNS event_trigger AS $$
            BEGIN INSERT INTO _test_ddl_log VALUES (tg_tag); END $$ LANGUAGE plpgsql
            """
        )
        await conn.execute(
            "CREATE EVENT TRIGGER _test_ddl_trigger ON ddl_command_start "
            "EXECUTE FUNCTION _test_log_ddl()"
        )
    finally:
        await conn.close()
    calls = init_calls(cls)

    try:
        await _connect_many(cls, dsn, CONCURRENT_WORKERS)
    finally:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DROP EVENT TRIGGER IF EXISTS _test_ddl_trigger")
            ddl = [r["tag"] for r in await conn.fetch("SELECT tag FROM _test_ddl_log")]
            await conn.execute("DROP TABLE _test_ddl_log")
            await conn.execute("DROP FUNCTION _test_log_ddl()")
            version = await conn.fetchval("SELECT MAX(version) FROM schema_versions")
        finally:
            await conn.close()

    assert len(calls) == 1
    assert ddl == []
    assert version == LATEST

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
from pyworkflow.storage.postgres import PostgresStorageBackend

CONCURRENT_WORKERS = 12  # the 2026-12-07 KEDA scale-out size

TARGETS = [
    pytest.param(
        PostgresStorageBackend,
        os.getenv("PYWORKFLOW_TEST_POSTGRES_DSN"),
        id="postgres",
        marks=[
            pytest.mark.skipif(
                not os.getenv("PYWORKFLOW_TEST_POSTGRES_DSN"),
                reason="PYWORKFLOW_TEST_POSTGRES_DSN not set",
            ),
            # Pre-existing, unrelated to #813: on an empty plain-Postgres database
            # PostgresMigrationRunner applies v5 (ALTER TABLE stream_subscriptions)
            # before _initialize_schema() creates that table, so init never
            # completes. Strict, so this flips to a failure once that is fixed.
            pytest.mark.xfail(
                raises=asyncpg.UndefinedTableError,
                strict=True,
                reason="fresh Postgres DB fails migration v5 (pre-existing on main)",
            ),
        ],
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
async def test_upgrade_with_pending_migration_applies_it(cls, dsn, init_calls):
    """A release that adds a migration: 12 workers start, it is applied exactly once.

    Simulated by rolling the database back to before v7 (drop the column v7
    adds and its schema_versions row).
    """
    await _drop_schema(dsn)
    await _connect_many(cls, dsn, 1)
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("ALTER TABLE stream_subscriptions DROP COLUMN result")
        await conn.execute("DELETE FROM schema_versions WHERE version = 7")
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
        assert await conn.fetchval("SELECT MAX(version) FROM schema_versions") == 7
    finally:
        await conn.close()

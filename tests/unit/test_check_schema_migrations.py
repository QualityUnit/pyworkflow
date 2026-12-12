"""Tests for scripts/check_schema_migrations.py (the CI schema-migration guard)."""

import importlib.util
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "check_schema_migrations", ROOT / "scripts" / "check_schema_migrations.py"
)
assert _spec and _spec.loader
csm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(csm)

MIGRATIONS = "pyworkflow/storage/migrations/base.py"
POSTGRES = "pyworkflow/storage/postgres.py"

BASE_MIGRATIONS = """
_v1 = Migration(version=1, description="baseline", up_sql="SELECT 1")
_v2 = Migration(version=2, description="add step_id", up_sql="SELECT 1")
"""

BASE_POSTGRES = '''
class PostgresMigrationRunner:
    async def apply_migration(self, migration):
        """Apply."""
        async with self._pool.acquire() as conn:
            if migration.version == 2:
                await conn.execute("ALTER TABLE events ADD COLUMN step_id TEXT")
            await conn.execute("INSERT INTO schema_versions VALUES ($1)", migration.version)


class PostgresStorageBackend:
    async def _initialize_schema(self):
        """Create tables."""
        async with pool.acquire() as conn:
            await conn.execute("CREATE TABLE IF NOT EXISTS workflow_runs (run_id TEXT)")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_status ON workflow_runs(status)")
'''


def _reader(files: dict[str, str]):
    return lambda path: textwrap.dedent(files[path]) if path in files else None


def _check(head_postgres: str, head_migrations: str = BASE_MIGRATIONS) -> list[str]:
    base = csm.collect(_reader({MIGRATIONS: BASE_MIGRATIONS, POSTGRES: BASE_POSTGRES}))
    head = csm.collect(_reader({MIGRATIONS: head_migrations, POSTGRES: head_postgres}))
    return csm.check(base, head)


V3_MIGRATION = (
    BASE_MIGRATIONS + '_v3 = Migration(version=3, description="idx", up_sql="SELECT 1")\n'
)


def test_unchanged_passes():
    assert _check(BASE_POSTGRES) == []


def test_new_inline_index_without_migration_fails():
    head = BASE_POSTGRES.replace(
        'idx_runs_status ON workflow_runs(status)")',
        'idx_runs_status ON workflow_runs(status)")\n'
        '            await conn.execute("CREATE INDEX IF NOT EXISTS idx_new ON workflow_runs(x)")',
    )
    errors = _check(head)
    assert len(errors) == 1
    assert "without a new migration" in errors[0]
    assert "PostgresStorageBackend._initialize_schema" in errors[0]


def test_new_index_with_new_migration_passes():
    head = BASE_POSTGRES.replace(
        '            await conn.execute("INSERT',
        "            elif migration.version == 3:\n"
        '                await conn.execute("CREATE INDEX IF NOT EXISTS idx_new ON workflow_runs(x)")\n'
        '            await conn.execute("INSERT',
    )
    assert _check(head, V3_MIGRATION) == []


def test_editing_shipped_migration_fails_even_with_new_version():
    head = BASE_POSTGRES.replace("ADD COLUMN step_id TEXT", "ADD COLUMN step_id TEXT NOT NULL")
    errors = _check(head, V3_MIGRATION)
    assert any("migration v2 has shipped and was edited" in e for e in errors)


def test_editing_shipped_migration_definition_fails():
    edited = BASE_MIGRATIONS.replace(
        'description="add step_id", up_sql="SELECT 1"',
        'description="add step_id", up_sql="SELECT 2"',
    )
    errors = _check(BASE_POSTGRES, edited)
    assert any("migration[v2]" in e for e in errors)


@pytest.mark.parametrize(
    "head",
    [
        # comment, docstring, log line and formatting changes are not schema changes
        BASE_POSTGRES.replace('"""Create tables."""', '"""Create all the tables."""'),
        BASE_POSTGRES.replace(
            '        async with pool.acquire() as conn:\n            await conn.execute("CREATE TABLE',
            "        # a new comment\n        logger.info('creating schema')\n"
            "        async with pool.acquire() as conn:\n            await conn.execute(\n"
            '                "CREATE TABLE',
        ).replace('(run_id TEXT)")', '(run_id TEXT)"\n            )', 1),
    ],
)
def test_non_schema_edits_pass(head):
    assert _check(head) == []


def test_version_going_backwards_fails():
    errors = _check(BASE_POSTGRES, BASE_MIGRATIONS.split("\n_v2")[0])
    assert any("went backwards" in e for e in errors)


def test_new_backend_class_is_not_an_edit():
    head = BASE_POSTGRES + textwrap.dedent(
        """
        class CitusMigrationRunner:
            async def apply_migration(self, migration):
                if migration.version == 2:
                    await conn.execute("ALTER TABLE events ADD COLUMN step_id TEXT")
        """
    )
    base = csm.collect(_reader({MIGRATIONS: BASE_MIGRATIONS, POSTGRES: BASE_POSTGRES}))
    files = {
        MIGRATIONS: BASE_MIGRATIONS,
        POSTGRES: BASE_POSTGRES,
        "pyworkflow/storage/citus.py": head,
    }
    assert csm.check(base, csm.collect(_reader(files))) == []


def test_current_repo_tracks_every_schema_function():
    """Every (file, class, method) in SCHEMA_FUNCTIONS still exists; a rename would
    silently drop it from the guard."""
    latest, fingerprints = csm.collect(
        lambda p: (ROOT / p).read_text() if (ROOT / p).exists() else None
    )
    for _path, cls, method in csm.SCHEMA_FUNCTIONS:
        assert f"{cls}.{method}" in fingerprints, f"{cls}.{method} not found"
    assert latest >= 7

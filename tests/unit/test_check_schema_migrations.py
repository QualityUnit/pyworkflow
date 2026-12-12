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
_v2 = Migration(version=2, description="add step_id", up_sql="SELECT 1", baseline=True)
"""

BASE_POSTGRES = '''
class PostgresMigrationRunner:
    async def ensure_schema_versions_table(self):
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_versions (version INT)")

    async def get_current_version(self):
        return await conn.fetchval("SELECT MAX(version) FROM schema_versions")

    async def apply_migration(self, migration):
        """Apply."""
        async with self._pool.acquire() as conn:
            if migration.version == 2:
                await self._v2_baseline(conn)
            await conn.execute("INSERT INTO schema_versions VALUES ($1)", migration.version)

    async def _v2_baseline(self, conn):
        """Never edit."""
        for ddl in (
            "CREATE TABLE IF NOT EXISTS workflow_runs (run_id TEXT)",
            "CREATE INDEX IF NOT EXISTS idx_runs_status ON workflow_runs(status)",
        ):
            await conn.execute(ddl)


class PostgresStorageBackend:
    async def _initialize_schema(self):
        """Run migrations."""
        if not await self._has_citus():
            raise RuntimeError("Run `CREATE EXTENSION citus;` first")
        await PostgresMigrationRunner(self._pool).run_migrations()
'''

V3_MIGRATION = (
    BASE_MIGRATIONS + '_v3 = Migration(version=3, description="idx", up_sql="SELECT 1")\n'
)

V3_BRANCH = (
    "            elif migration.version == 3:\n"
    "                await self._v3_add_index(conn)\n"
    '            await conn.execute("INSERT'
)
V3_METHOD = """
    async def _v3_add_index(self, conn):
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_new ON workflow_runs(x)")


class PostgresStorageBackend:"""


def _reader(files: dict[str, str]):
    return lambda path: textwrap.dedent(files[path]) if path in files else None


def _collect(files: dict[str, str]):
    return csm.collect(_reader(files), [p for p in files if p != MIGRATIONS])


def _check(head_postgres: str, head_migrations: str = BASE_MIGRATIONS) -> list[str]:
    base = _collect({MIGRATIONS: BASE_MIGRATIONS, POSTGRES: BASE_POSTGRES})
    head = _collect({MIGRATIONS: head_migrations, POSTGRES: head_postgres})
    errors = csm.find_misplaced_ddl(POSTGRES, textwrap.dedent(head_postgres))
    return errors + csm.check(base, head)


def _add_v3(postgres: str = BASE_POSTGRES) -> str:
    return postgres.replace('            await conn.execute("INSERT', V3_BRANCH).replace(
        "\n\nclass PostgresStorageBackend:", V3_METHOD
    )


def test_unchanged_passes():
    assert _check(BASE_POSTGRES) == []


# --- rule 1: placement ---------------------------------------------------------------


def test_ddl_in_backend_fails_even_with_new_migration():
    head = BASE_POSTGRES.replace(
        "        await PostgresMigrationRunner",
        '        await conn.execute("CREATE INDEX IF NOT EXISTS idx_x ON events(x)")\n'
        "        await PostgresMigrationRunner",
    )
    errors = _check(head, V3_MIGRATION)
    assert len(errors) == 1
    assert "outside a *MigrationRunner class" in errors[0]
    assert "CREATE INDEX" in errors[0]


@pytest.mark.parametrize(
    "ddl",
    [
        "ALTER TABLE events ADD COLUMN x TEXT",
        "DROP INDEX idx_runs_status",
        "create unique index idx_x on events(x)",
        "SELECT create_distributed_table('events', 'run_id')",
        "SELECT create_reference_table('schedules')",
    ],
)
def test_module_level_ddl_constant_fails(ddl):
    src = BASE_POSTGRES + f'\n_SCHEMA = ["{ddl}"]\n'
    errors = csm.find_misplaced_ddl(POSTGRES, textwrap.dedent(src))
    assert len(errors) == 1


def test_ddl_in_fstring_fails():
    src = BASE_POSTGRES + '\ndef f(t):\n    return f"CREATE TABLE IF NOT EXISTS {t} (x INT)"\n'
    assert len(csm.find_misplaced_ddl(POSTGRES, textwrap.dedent(src))) == 1


def test_ddl_in_docstring_error_message_and_migration_definition_passes():
    # Docstrings and raise messages are text, not DDL the code runs; up_sql is a migration.
    src = (
        BASE_POSTGRES
        + '\ndef f():\n    """Runs CREATE TABLE workflow_runs."""\n'
        + 'm = Migration(version=9, description="d", up_sql="CREATE INDEX i ON t(x)")\n'
    )
    assert csm.find_misplaced_ddl(POSTGRES, textwrap.dedent(src)) == []


def test_unmanaged_file_is_exempt():
    path = next(iter(csm.UNMANAGED_FILES))
    assert csm.find_misplaced_ddl(path, 'X = "CREATE TABLE t (x INT)"\n') == []


# --- rule 2: immutability -------------------------------------------------------------


def test_new_migration_passes():
    assert _check(_add_v3(), V3_MIGRATION) == []


def test_new_migration_code_without_registered_migration_fails():
    errors = _check(_add_v3())
    assert any("no Migration(version=3) is registered" in e for e in errors)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # edit the shipped baseline method
        ("ON workflow_runs(status)", "ON workflow_runs(status, created_at)"),
        # edit the shipped apply_migration branch
        ("await self._v2_baseline(conn)", "await self._v2_baseline(conn, extra=True)"),
    ],
)
def test_editing_shipped_migration_fails_even_with_new_version(old, new):
    head = _add_v3(BASE_POSTGRES.replace(old, new))
    errors = _check(head, V3_MIGRATION)
    assert len(errors) == 1
    assert "migration v2 has shipped and was edited" in errors[0]


def test_removing_shipped_migration_fails():
    head = BASE_POSTGRES.replace("async def _v2_baseline", "async def _baseline")
    errors = _check(head)
    assert any("_v2_baseline[v2]: migration v2 has shipped and was removed" in e for e in errors)


def test_editing_shipped_migration_definition_fails():
    edited = BASE_MIGRATIONS.replace(
        'description="add step_id", up_sql="SELECT 1"',
        'description="add step_id", up_sql="SELECT 2"',
    )
    errors = _check(BASE_POSTGRES, edited)
    assert any("migration[v2]" in e for e in errors)


def test_unversioned_runner_ddl_change_needs_new_migration():
    head = BASE_POSTGRES.replace("(version INT)", "(version INT, note TEXT)")
    errors = _check(head)
    assert len(errors) == 1
    assert "without a new migration" in errors[0]
    assert "ensure_schema_versions_table" in errors[0]
    assert _check(_add_v3(head), V3_MIGRATION) == []


def test_runner_code_without_ddl_is_not_tracked():
    head = BASE_POSTGRES.replace("SELECT MAX(version)", "SELECT COALESCE(MAX(version), 0)")
    assert _check(head) == []


@pytest.mark.parametrize(
    "head",
    [
        # comment, docstring, log line and formatting changes are not schema changes
        BASE_POSTGRES.replace('"""Never edit."""', '"""Never, ever edit."""'),
        BASE_POSTGRES.replace(
            "        for ddl in (",
            "        # a new comment\n        logger.info('creating schema')\n        for ddl in (",
        ),
    ],
)
def test_non_schema_edits_pass(head):
    assert _check(head) == []


def test_version_going_backwards_fails():
    errors = _check(BASE_POSTGRES, BASE_MIGRATIONS.split("\n_v2")[0])
    assert any("went backwards" in e for e in errors)


def test_new_backend_runner_is_not_an_edit():
    citus = textwrap.dedent(
        """
        class CitusMigrationRunner:
            async def _v2_baseline(self, conn):
                await conn.execute("CREATE TABLE IF NOT EXISTS events (x INT)")
        """
    )
    base = _collect({MIGRATIONS: BASE_MIGRATIONS, POSTGRES: BASE_POSTGRES})
    head = _collect(
        {MIGRATIONS: BASE_MIGRATIONS, POSTGRES: BASE_POSTGRES, "pyworkflow/storage/citus.py": citus}
    )
    assert csm.check(base, head) == []


# --- the real repository --------------------------------------------------------------


def test_current_repo_has_no_ddl_outside_migrations():
    errors = []
    for path in sorted((ROOT / "pyworkflow").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        errors += csm.find_misplaced_ddl(rel, path.read_text())
    assert errors == []


def test_current_repo_migrations_are_tracked():
    """Each SQL backend's runner has its baseline tracked as versioned code."""
    paths = [str(p.relative_to(ROOT)) for p in (ROOT / "pyworkflow").rglob("*.py")]
    latest, fingerprints = csm.collect(
        lambda p: (ROOT / p).read_text() if (ROOT / p).exists() else None, paths
    )
    assert latest >= 8
    for backend in ("postgres", "citus", "sqlite", "mysql"):
        assert any(
            k.startswith(f"pyworkflow/storage/{backend}.py:") and k.endswith("_v8_baseline[v8]")
            for k in fingerprints
        ), backend
    for key in fingerprints:
        version = csm._key_version(key)
        assert version is None or version <= latest, key


# --- evasions found by the E2E review ---------------------------------------------------


@pytest.mark.parametrize(
    "snippet",
    [
        'DDL = "CREATE " + "INDEX IF NOT EXISTS idx_x ON events(x)"',
        'DDL = "{} INDEX IF NOT EXISTS idx_x ON events(x)".format("CREATE")',
        'DDL = getattr("{} TABLE t (x INT)", "format")("CREATE")',
        'async def up(conn):\n    await conn.execute("ALTER " + "TABLE events ADD x INT")',
    ],
)
def test_ddl_assembled_from_fragments_fails(snippet):
    src = textwrap.dedent(BASE_POSTGRES) + "\n" + snippet + "\n"
    assert len(csm.find_misplaced_ddl(POSTGRES, src)) == 1


def test_prose_and_log_lines_are_not_ddl():
    src = textwrap.dedent(BASE_POSTGRES) + textwrap.dedent(
        """
        def f(kind):
            logger.info(f"Will CREATE the TABLE for {kind}")
            msg = "could not create the run for " + kind
            return msg
        """
    )
    assert csm.find_misplaced_ddl(POSTGRES, src) == []


def test_runner_class_attribute_ddl_change_needs_new_migration():
    base = BASE_POSTGRES.replace(
        "class PostgresMigrationRunner:\n",
        'class PostgresMigrationRunner:\n    EXTRA = "CREATE INDEX IF NOT EXISTS i ON t(a)"\n\n',
    )
    head = base.replace("ON t(a)", "ON t(a, b)")
    before = _collect({MIGRATIONS: BASE_MIGRATIONS, POSTGRES: base})
    after = _collect({MIGRATIONS: BASE_MIGRATIONS, POSTGRES: head})
    errors = csm.check(before, after)
    assert len(errors) == 1 and "<class attributes>" in errors[0]


def test_apply_migration_ddl_outside_version_branches_needs_new_migration():
    head = BASE_POSTGRES.replace(
        '            await conn.execute("INSERT',
        '            await conn.execute("CREATE INDEX IF NOT EXISTS i ON t(a)")\n'
        '            await conn.execute("INSERT',
    )
    errors = _check(head)
    assert len(errors) == 1
    assert "apply_migration" in errors[0] and "without a new migration" in errors[0]


def test_code_for_unregistered_version_below_latest_fails():
    migrations = (
        BASE_MIGRATIONS + '_v11 = Migration(version=11, description="x", up_sql="SELECT 1")\n'
    )
    head = BASE_POSTGRES.replace(
        "\n\nclass PostgresStorageBackend:",
        '\n    async def _v10_foo(self, conn):\n        await conn.execute("CREATE INDEX i ON t(a)")'
        "\n\n\nclass PostgresStorageBackend:",
    )
    errors = _check(head, migrations)
    assert any("no Migration(version=10) is registered" in e for e in errors)

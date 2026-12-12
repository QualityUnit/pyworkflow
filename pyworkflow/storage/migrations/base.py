"""
Base classes for the database migration framework.

Provides Migration dataclass, MigrationRegistry for tracking migrations,
and MigrationRunner abstract base class for backend-specific implementations.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from loguru import logger


@dataclass
class Migration:
    """
    Represents a database schema migration.

    Attributes:
        version: Integer version number (must be unique and sequential)
        description: Human-readable description of what the migration does
        up_sql: SQL to apply the migration (can be None for Python-based migrations)
        down_sql: SQL to rollback the migration (optional, for future use)
        up_func: Optional Python function for complex migrations (receives connection)
        baseline: True if this migration creates the complete schema as of its
            version (every table, index and, on Citus, distribution), creating
            only what is missing. A fresh database applies the latest baseline
            and records every earlier version as applied, instead of replaying
            history. An existing database applies it like any other migration,
            which fills in anything it lacks.
    """

    version: int
    description: str
    up_sql: str | None = None
    down_sql: str | None = None
    up_func: Callable[[Any], Any] | None = None
    baseline: bool = False

    def __post_init__(self) -> None:
        if self.version < 1:
            raise ValueError("Migration version must be >= 1")
        if not self.up_sql and not self.up_func:
            raise ValueError("Migration must have either up_sql or up_func")


@dataclass
class AppliedMigration:
    """
    Record of an applied migration.

    Attributes:
        version: Migration version number
        applied_at: When the migration was applied
        description: Description of the migration
    """

    version: int
    applied_at: datetime
    description: str


class MigrationRegistry:
    """
    Registry for managing and tracking migrations.

    Maintains an ordered list of migrations and provides methods to
    get pending migrations based on the current database version.
    """

    def __init__(self) -> None:
        self._migrations: dict[int, Migration] = {}

    def register(self, migration: Migration) -> None:
        """
        Register a migration.

        Args:
            migration: Migration to register

        Raises:
            ValueError: If a migration with the same version already exists
        """
        if migration.version in self._migrations:
            raise ValueError(f"Migration version {migration.version} already registered")
        self._migrations[migration.version] = migration

    def get_all(self) -> list[Migration]:
        """
        Get all registered migrations, ordered by version.

        Returns:
            List of migrations sorted by version ascending
        """
        return [self._migrations[v] for v in sorted(self._migrations.keys())]

    def get_pending(self, current_version: int) -> list[Migration]:
        """
        Get migrations that need to be applied.

        Args:
            current_version: Current schema version (0 if fresh database)

        Returns:
            List of migrations with version > current_version, sorted ascending
        """
        return [self._migrations[v] for v in sorted(self._migrations.keys()) if v > current_version]

    def get_latest_baseline(self) -> Migration | None:
        """
        Get the highest-versioned baseline migration.

        Returns:
            The latest migration with ``baseline=True``, or None if there is none
        """
        baselines = [m for m in self._migrations.values() if m.baseline]
        return max(baselines, key=lambda m: m.version) if baselines else None

    def get_latest_version(self) -> int:
        """
        Get the latest migration version.

        Returns:
            Highest registered version, or 0 if no migrations
        """
        return max(self._migrations.keys()) if self._migrations else 0

    def get(self, version: int) -> Migration | None:
        """
        Get a specific migration by version.

        Args:
            version: Migration version number

        Returns:
            Migration if found, None otherwise
        """
        return self._migrations.get(version)


# Global migration registry for SQL backends
_global_registry = MigrationRegistry()


def get_global_registry() -> MigrationRegistry:
    """Get the global migration registry."""
    return _global_registry


def register_migration(migration: Migration) -> None:
    """Register a migration in the global registry."""
    _global_registry.register(migration)


class MigrationRunner(ABC):
    """
    Abstract base class for running migrations on a storage backend.

    Subclasses must implement the backend-specific methods for:
    - Ensuring the schema_versions table exists
    - Getting the current schema version
    - Applying individual migrations
    - Detecting existing schemas (for backward compatibility)
    """

    def __init__(self, registry: MigrationRegistry | None = None) -> None:
        """
        Initialize the migration runner.

        Args:
            registry: Migration registry to use (defaults to global registry)
        """
        self.registry = registry or get_global_registry()

    @abstractmethod
    async def ensure_schema_versions_table(self) -> None:
        """
        Create the schema_versions table if it doesn't exist.

        The table should have:
        - version: INTEGER PRIMARY KEY
        - applied_at: TIMESTAMP NOT NULL
        - description: TEXT
        """
        pass

    @abstractmethod
    async def get_current_version(self) -> int:
        """
        Get the current schema version from the database.

        Returns:
            Current version (highest applied), or 0 if no migrations applied
        """
        pass

    @abstractmethod
    async def apply_migration(self, migration: Migration) -> None:
        """
        Apply a single migration.

        This should:
        1. Execute the migration SQL/function in a transaction
        2. Record the migration in schema_versions
        3. Rollback on failure

        Args:
            migration: Migration to apply

        Raises:
            Exception: If migration fails
        """
        pass

    @abstractmethod
    async def detect_existing_schema(self) -> bool:
        """
        Detect if the database has an existing schema (pre-versioning).

        This is used for backward compatibility with databases created
        before the migration framework was added. If tables exist but
        no schema_versions table, we assume it's a V1 schema.

        Returns:
            True if existing schema detected, False if fresh database
        """
        pass

    @abstractmethod
    async def record_baseline_version(self, version: int, description: str) -> None:
        """
        Record a baseline version without running migrations.

        Used when detecting an existing schema to mark it as a known version.

        Args:
            version: Version number to record
            description: Description of the baseline
        """
        pass

    async def run_migrations(self) -> list[AppliedMigration]:
        """
        Run all pending migrations.

        This is the main entry point for the migration runner. It:
        1. Ensures the schema_versions table exists
        2. Detects existing schemas and records baseline if needed
        3. Applies all pending migrations in order

        Returns:
            List of applied migrations

        Raises:
            Exception: If any migration fails (partial migrations are rolled back)
        """
        runner_name = type(self).__name__
        logger.info(f"MIGRATION: run_migrations() called on {runner_name}")

        # Ensure we have a schema_versions table
        await self.ensure_schema_versions_table()

        # Get current version
        current_version = await self.get_current_version()
        logger.info(
            f"MIGRATION: current schema version = {current_version}",
            runner=runner_name,
        )

        applied: list[AppliedMigration] = []

        # If no migrations recorded, check for existing schema
        if current_version == 0:
            has_existing_schema = await self.detect_existing_schema()
            if has_existing_schema:
                # Database has tables but no version tracking
                # Assume it's at V1 (original schema)
                logger.info(
                    "MIGRATION: existing schema detected — recording baseline v1",
                    runner=runner_name,
                )
                await self.record_baseline_version(1, "Baseline: original schema")
                current_version = 1
            else:
                baseline = self.registry.get_latest_baseline()
                if baseline is not None:
                    # Fresh database: create the whole schema from the latest
                    # baseline instead of replaying every migration since v1.
                    logger.info(
                        f"MIGRATION: fresh database — applying baseline v{baseline.version}",
                        runner=runner_name,
                    )
                    # Stamp the earlier versions first, highest first: from the
                    # first row on, MAX(version) is baseline - 1, so a process that
                    # dies at any point leaves a database whose next start simply
                    # (re)applies the idempotent baseline. Applying the baseline
                    # first could instead leave tables with no version rows, which
                    # the next start would mistake for a pre-versioning schema.
                    earlier_versions = [
                        m for m in self.registry.get_all() if m.version < baseline.version
                    ]
                    for earlier in reversed(earlier_versions):
                        await self.record_baseline_version(earlier.version, earlier.description)
                    await self.apply_migration(baseline)
                    applied.append(
                        AppliedMigration(
                            version=baseline.version,
                            applied_at=datetime.now(UTC),
                            description=baseline.description,
                        )
                    )
                    current_version = baseline.version

        # Get and apply pending migrations
        pending = self.registry.get_pending(current_version)
        pending_versions = [m.version for m in pending]
        logger.info(
            f"MIGRATION: pending migrations = {pending_versions}",
            runner=runner_name,
            current_version=current_version,
        )
        for migration in pending:
            logger.info(
                f"MIGRATION: applying v{migration.version} — {migration.description}",
                runner=runner_name,
                version=migration.version,
            )
            try:
                await self.apply_migration(migration)
            except Exception:
                logger.exception(
                    f"MIGRATION: v{migration.version} FAILED — {migration.description}",
                    runner=runner_name,
                    version=migration.version,
                )
                raise
            logger.info(
                f"MIGRATION: v{migration.version} applied successfully",
                runner=runner_name,
                version=migration.version,
            )
            applied.append(
                AppliedMigration(
                    version=migration.version,
                    applied_at=datetime.now(UTC),
                    description=migration.description,
                )
            )

        logger.info(
            f"MIGRATION: run_migrations() completed, applied {len(applied)} migration(s)",
            runner=runner_name,
            applied_versions=[a.version for a in applied],
        )
        return applied


# =============================================================================
# Migration Definitions
# =============================================================================

# Version 1: Baseline schema (represents the original schema before versioning)
# This is auto-detected for existing databases

_v1_migration = Migration(
    version=1,
    description="Baseline: original schema",
    up_sql="SELECT 1",  # No-op, baseline is detected not applied
)
register_migration(_v1_migration)


# Version 2: Add step_id column to events table for optimized queries
# The actual SQL is backend-specific, but we define the Python function here
# to handle the backfill logic

_v2_migration = Migration(
    version=2,
    description="Add step_id column to events table for optimized has_event() queries",
    # SQL is None because each backend has different syntax
    # The up_func will be set by each backend's runner
    up_sql="SELECT 1",  # Placeholder, actual migration is in backend runners
)
register_migration(_v2_migration)


# Version 3: Restructure signals table — PK changes from signal_id to
# (stream_run_id, sequence). Drops and recreates the table.
_v3_migration = Migration(
    version=3,
    description="Restructure signals table: PK (stream_id, stream_run_id, sequence), drop and recreate",
    up_sql="SELECT 1",  # Placeholder, actual migration is in backend runners
)
register_migration(_v3_migration)


# Version 4: Drop FK constraints on stream_id — streams are code-defined
# via @stream_workflow decorators, so the streams table is not the source of truth.
_v4_migration = Migration(
    version=4,
    description="Drop FK constraints referencing streams table — streams are code-defined",
    up_sql="SELECT 1",  # Placeholder, actual migration is in backend runners
)
register_migration(_v4_migration)


# Version 5: Add stream_run_id column to stream_subscriptions and a
# scheduled_signals table for the schedule_signal() primitive.
_v5_migration = Migration(
    version=5,
    description=(
        "Add stream_run_id to stream_subscriptions (+index) and create "
        "scheduled_signals table for time-delayed signal delivery"
    ),
    up_sql="SELECT 1",  # Placeholder, actual migration is in backend runners
)
register_migration(_v5_migration)


# Version 6: Add parent linkage columns to stream_subscriptions so that
# stream-step dispatchers running in separate Celery tasks can resume
# the parent @workflow via resume_hook() instead of pinning a worker.
_v6_migration = Migration(
    version=6,
    description=(
        "Add parent_run_id + parent_hook_token to stream_subscriptions "
        "for hook-based parent workflow resumption"
    ),
    up_sql="SELECT 1",  # Placeholder, actual migration is in backend runners
)
register_migration(_v6_migration)


# Version 7: Add result JSONB column to stream_subscriptions so stream
# steps can publish their output payload back to the parent @workflow
# via run_stream_workflow's return value (no checkpoint round-trip).
_v7_migration = Migration(
    version=7,
    description="Add result column to stream_subscriptions for step output payloads",
    up_sql="SELECT 1",  # Placeholder, actual migration is in backend runners
)
register_migration(_v7_migration)


# Version 8: Baseline — the complete schema as of v8, and the point where the
# inline CREATE ... IF NOT EXISTS sweep that every worker used to run on start
# moved into migrations (issue #813). From here on, migrations are the only
# place schema DDL lives.
# - Fresh database: applying v8 creates every table, index and (Citus)
#   distribution; v1..v7 are recorded as applied without running them.
# - Existing database (v1..v7): v8 runs after the pending migrations and
#   creates only what is missing, so a database the old inline sweep kept
#   complete gets no DDL at all.
_v8_migration = Migration(
    version=8,
    description="Baseline: complete schema; creates any missing table, index or distribution",
    up_sql="SELECT 1",  # Placeholder, actual migration is in backend runners
    baseline=True,
)
register_migration(_v8_migration)

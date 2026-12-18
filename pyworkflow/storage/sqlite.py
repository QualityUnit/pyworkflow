"""
SQLite storage backend using aiosqlite.

This backend stores workflow data in a single SQLite database file, suitable for:
- Development and testing
- Single-machine deployments
- Small to medium production workloads

Provides ACID guarantees and efficient querying with SQL indexes.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from pyworkflow.engine.events import Event, EventType
from pyworkflow.storage._fs import ensure_private_dir, ensure_private_file
from pyworkflow.storage.base import (
    UNSCOPED_STREAM_RUN_ID,
    StorageBackend,
    clamp_list_page,
    escape_like,
    require_hook_run_id,
    scope_from_storage,
    warn_hook_lookup_without_run_id,
)
from pyworkflow.storage.migrations import Migration, MigrationRegistry, MigrationRunner
from pyworkflow.storage.schemas import (
    Hook,
    HookStatus,
    OverlapPolicy,
    RunStatus,
    Schedule,
    ScheduleSpec,
    ScheduleStatus,
    StepExecution,
    WorkflowRun,
)

# Columns needed by list/summary views, in the exact order consumed by
# _row_to_workflow_run_summary (positional). Excludes the heavy payload columns
# (input_args, input_kwargs, result, metadata) which a list view never renders. See issue #482.
RUN_SUMMARY_COLUMNS = (
    "run_id, workflow_name, status, created_at, updated_at, started_at, completed_at, "
    "error, idempotency_key, max_duration, recovery_attempts, max_recovery_attempts, "
    "recover_on_worker_loss, parent_run_id, nesting_depth, continued_from_run_id, "
    "continued_to_run_id"
)


_SCOPED_SUBSCRIPTIONS_UNSUPPORTED = (
    "{backend} does not persist stream_run_id on stream subscriptions, so it cannot keep "
    "stream runs isolated. Only unscoped streams are supported on this backend; use the "
    "PostgreSQL/Citus backend for stream workflows."
)


class SQLiteMigrationRunner(MigrationRunner):
    """SQLite-specific migration runner."""

    def __init__(self, db: aiosqlite.Connection, registry: MigrationRegistry | None = None) -> None:
        super().__init__(registry)
        self._db = db

    async def ensure_schema_versions_table(self) -> None:
        """Create schema_versions table if it doesn't exist.

        Checks the catalog first, so a started database gets no DDL at all.
        """
        async with self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_versions'"
        ) as cursor:
            if await cursor.fetchone():
                return
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS schema_versions (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMP NOT NULL,
                description TEXT
            )
        """)
        await self._db.commit()

    async def get_current_version(self) -> int:
        """Get the highest applied migration version."""
        async with self._db.execute(
            "SELECT COALESCE(MAX(version), 0) as version FROM schema_versions"
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def detect_existing_schema(self) -> bool:
        """Check if the events table exists (pre-versioning database)."""
        async with self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='events'"
        ) as cursor:
            row = await cursor.fetchone()
            return row is not None

    async def record_baseline_version(self, version: int, description: str) -> None:
        """Record a baseline version without running migrations."""
        await self._db.execute(
            """
            INSERT OR IGNORE INTO schema_versions (version, applied_at, description)
            VALUES (?, ?, ?)
            """,
            (version, datetime.now(UTC).isoformat(), description),
        )
        await self._db.commit()

    async def apply_migration(self, migration: Migration) -> None:
        """Apply a migration with SQLite-specific handling."""
        if migration.version == 2:
            # V2: Add step_id column to events table
            # First check if events table exists (fresh databases won't have it yet)
            async with self._db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='events'"
            ) as cursor:
                table_exists = await cursor.fetchone() is not None

            if table_exists:
                # SQLite doesn't have IF NOT EXISTS for columns, so check first
                async with self._db.execute("PRAGMA table_info(events)") as cursor:
                    columns = await cursor.fetchall()
                    column_names = [col[1] for col in columns]

                if "step_id" not in column_names:
                    await self._db.execute("ALTER TABLE events ADD COLUMN step_id TEXT")

                # Create index for optimized has_event() queries
                await self._db.execute("""
                    CREATE INDEX IF NOT EXISTS idx_events_run_id_step_id_type
                    ON events(run_id, step_id, type)
                """)

                # Backfill step_id from JSON data using json_extract
                await self._db.execute("""
                    UPDATE events
                    SET step_id = json_extract(data, '$.step_id')
                    WHERE step_id IS NULL
                      AND json_extract(data, '$.step_id') IS NOT NULL
                """)

                await self._db.commit()
            # If table doesn't exist, schema will be created with step_id column
        elif migration.version == 3:
            # V3: Restructure signals table — PK changes to (stream_id, stream_run_id, sequence).
            await self._db.execute("DROP TABLE IF EXISTS signal_acknowledgments")
            await self._db.execute("DROP TABLE IF EXISTS signals")
            await self._db.execute("""
                CREATE TABLE signals (
                    stream_run_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    signal_id TEXT NOT NULL,
                    stream_id TEXT NOT NULL,
                    signal_type TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    published_at TIMESTAMP NOT NULL,
                    source_run_id TEXT,
                    metadata TEXT DEFAULT '{}',
                    PRIMARY KEY (stream_id, stream_run_id, sequence)
                    /* stream_id is not FK-constrained — streams are code-defined */
                )
            """)
            await self._db.execute(
                "CREATE UNIQUE INDEX idx_signals_signal_id ON signals(signal_id)"
            )
            await self._db.execute("""
                CREATE TABLE signal_acknowledgments (
                    signal_id TEXT NOT NULL,
                    step_run_id TEXT NOT NULL,
                    acknowledged_at TIMESTAMP NOT NULL,
                    PRIMARY KEY (signal_id, step_run_id)
                )
            """)
            await self._db.commit()
        elif migration.version == 8:
            await self._v8_baseline()
        elif migration.up_func:
            await migration.up_func(self._db)
        elif migration.up_sql and migration.up_sql != "SELECT 1":
            await self._db.execute(migration.up_sql)
            await self._db.commit()

        # Record the migration
        await self._db.execute(
            """
            INSERT INTO schema_versions (version, applied_at, description)
            VALUES (?, ?, ?)
            """,
            (migration.version, datetime.now(UTC).isoformat(), migration.description),
        )
        await self._db.commit()

    async def _v8_baseline(self) -> None:
        """Migration v8 (baseline): the complete schema as of v8.

        Every statement is CREATE ... IF NOT EXISTS, so an existing database only
        gets what it lacks. A fresh database gets everything here instead of
        replaying v1..v7.

        Never edit this method (CI enforces it): change the schema with a new
        migration.
        """
        for _name, ddl in (
            (
                "workflow_runs",
                """
                    CREATE TABLE IF NOT EXISTS workflow_runs (
                        run_id TEXT PRIMARY KEY,
                        workflow_name TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TIMESTAMP NOT NULL,
                        updated_at TIMESTAMP NOT NULL,
                        started_at TIMESTAMP,
                        completed_at TIMESTAMP,
                        input_args TEXT NOT NULL DEFAULT '[]',
                        input_kwargs TEXT NOT NULL DEFAULT '{}',
                        result TEXT,
                        error TEXT,
                        idempotency_key TEXT,
                        max_duration TEXT,
                        metadata TEXT DEFAULT '{}',
                        recovery_attempts INTEGER DEFAULT 0,
                        max_recovery_attempts INTEGER DEFAULT 3,
                        recover_on_worker_loss INTEGER DEFAULT 1,
                        parent_run_id TEXT,
                        nesting_depth INTEGER DEFAULT 0,
                        continued_from_run_id TEXT,
                        continued_to_run_id TEXT,
                        FOREIGN KEY (parent_run_id) REFERENCES workflow_runs(run_id)
                    )
                """,
            ),
            (
                "idx_runs_status",
                "CREATE INDEX IF NOT EXISTS idx_runs_status ON workflow_runs(status)",
            ),
            (
                "idx_runs_workflow_name",
                "CREATE INDEX IF NOT EXISTS idx_runs_workflow_name ON workflow_runs(workflow_name)",
            ),
            (
                "idx_runs_created_at",
                "CREATE INDEX IF NOT EXISTS idx_runs_created_at ON workflow_runs(created_at DESC)",
            ),
            (
                "idx_runs_created_at_run_id",
                "CREATE INDEX IF NOT EXISTS idx_runs_created_at_run_id "
                "ON workflow_runs(created_at DESC, run_id DESC)",
            ),
            (
                "idx_runs_idempotency_key",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_idempotency_key "
                "ON workflow_runs(idempotency_key) WHERE idempotency_key IS NOT NULL",
            ),
            (
                "idx_runs_parent_run_id",
                "CREATE INDEX IF NOT EXISTS idx_runs_parent_run_id ON workflow_runs(parent_run_id)",
            ),
            (
                "events",
                """
                    CREATE TABLE IF NOT EXISTS events (
                        event_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        sequence INTEGER NOT NULL,
                        type TEXT NOT NULL,
                        timestamp TIMESTAMP NOT NULL,
                        data TEXT NOT NULL DEFAULT '{}',
                        step_id TEXT,
                        FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                    )
                """,
            ),
            (
                "idx_events_run_id_sequence",
                "CREATE INDEX IF NOT EXISTS idx_events_run_id_sequence ON events(run_id, sequence)",
            ),
            (
                "idx_events_run_id_type",
                "CREATE INDEX IF NOT EXISTS idx_events_run_id_type ON events(run_id, type)",
            ),
            (
                "idx_events_run_id_step_id_type",
                "CREATE INDEX IF NOT EXISTS idx_events_run_id_step_id_type "
                "ON events(run_id, step_id, type)",
            ),
            (
                "steps",
                """
                    CREATE TABLE IF NOT EXISTS steps (
                        step_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        step_name TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TIMESTAMP NOT NULL,
                        started_at TIMESTAMP,
                        completed_at TIMESTAMP,
                        input_args TEXT NOT NULL DEFAULT '[]',
                        input_kwargs TEXT NOT NULL DEFAULT '{}',
                        result TEXT,
                        error TEXT,
                        retry_count INTEGER DEFAULT 0,
                        FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                    )
                """,
            ),
            (
                "idx_steps_run_id",
                "CREATE INDEX IF NOT EXISTS idx_steps_run_id ON steps(run_id)",
            ),
            (
                "hooks",
                """
                    CREATE TABLE IF NOT EXISTS hooks (
                        run_id TEXT NOT NULL,
                        hook_id TEXT NOT NULL,
                        token TEXT UNIQUE NOT NULL,
                        created_at TIMESTAMP NOT NULL,
                        received_at TIMESTAMP,
                        expires_at TIMESTAMP,
                        status TEXT NOT NULL,
                        payload TEXT,
                        metadata TEXT DEFAULT '{}',
                        PRIMARY KEY (run_id, hook_id),
                        FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                    )
                """,
            ),
            (
                "idx_hooks_token",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_hooks_token ON hooks(token)",
            ),
            (
                "idx_hooks_run_id",
                "CREATE INDEX IF NOT EXISTS idx_hooks_run_id ON hooks(run_id)",
            ),
            (
                "idx_hooks_status",
                "CREATE INDEX IF NOT EXISTS idx_hooks_status ON hooks(status)",
            ),
            (
                "schedules",
                """
                    CREATE TABLE IF NOT EXISTS schedules (
                        schedule_id TEXT PRIMARY KEY,
                        workflow_name TEXT NOT NULL,
                        spec TEXT NOT NULL,
                        spec_type TEXT NOT NULL,
                        timezone TEXT,
                        input_args TEXT NOT NULL DEFAULT '[]',
                        input_kwargs TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL,
                        overlap_policy TEXT NOT NULL,
                        next_run_time TIMESTAMP,
                        last_run_time TIMESTAMP,
                        running_run_ids TEXT DEFAULT '[]',
                        metadata TEXT DEFAULT '{}',
                        created_at TIMESTAMP NOT NULL,
                        updated_at TIMESTAMP NOT NULL,
                        paused_at TIMESTAMP,
                        deleted_at TIMESTAMP
                    )
                """,
            ),
            (
                "idx_schedules_status",
                "CREATE INDEX IF NOT EXISTS idx_schedules_status ON schedules(status)",
            ),
            (
                "idx_schedules_next_run_time",
                "CREATE INDEX IF NOT EXISTS idx_schedules_next_run_time "
                "ON schedules(next_run_time)",
            ),
            (
                "idx_schedules_workflow_name",
                "CREATE INDEX IF NOT EXISTS idx_schedules_workflow_name "
                "ON schedules(workflow_name)",
            ),
            (
                "cancellation_flags",
                """
                    CREATE TABLE IF NOT EXISTS cancellation_flags (
                        run_id TEXT PRIMARY KEY,
                        created_at TIMESTAMP NOT NULL,
                        FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                    )
                """,
            ),
            (
                "checkpoints",
                """
                    CREATE TABLE IF NOT EXISTS checkpoints (
                        step_run_id TEXT PRIMARY KEY,
                        data TEXT NOT NULL,
                        created_at TIMESTAMP NOT NULL,
                        updated_at TIMESTAMP NOT NULL
                    )
                """,
            ),
            (
                "streams",
                """
                    CREATE TABLE IF NOT EXISTS streams (
                        stream_id TEXT PRIMARY KEY,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TIMESTAMP NOT NULL,
                        metadata TEXT DEFAULT '{}'
                    )
                """,
            ),
            (
                "signals",
                """
                    CREATE TABLE IF NOT EXISTS signals (
                        stream_run_id TEXT NOT NULL,
                        sequence INTEGER NOT NULL,
                        signal_id TEXT NOT NULL,
                        stream_id TEXT NOT NULL,
                        signal_type TEXT NOT NULL,
                        payload TEXT NOT NULL DEFAULT '{}',
                        published_at TIMESTAMP NOT NULL,
                        source_run_id TEXT,
                        metadata TEXT DEFAULT '{}',
                        PRIMARY KEY (stream_id, stream_run_id, sequence)
                        /* stream_id is not FK-constrained — streams are code-defined */
                    )
                """,
            ),
            (
                "idx_signals_signal_id",
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_signals_signal_id ON signals(signal_id)",
            ),
            (
                "stream_subscriptions",
                """
                    CREATE TABLE IF NOT EXISTS stream_subscriptions (
                        stream_id TEXT NOT NULL,
                        step_run_id TEXT NOT NULL,
                        signal_types TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL DEFAULT 'waiting',
                        created_at TIMESTAMP NOT NULL,
                        PRIMARY KEY (stream_id, step_run_id)
                        /* stream_id is not FK-constrained — streams are code-defined */
                    )
                """,
            ),
            (
                "idx_subscriptions_status",
                "CREATE INDEX IF NOT EXISTS idx_subscriptions_status "
                "ON stream_subscriptions(stream_id, status)",
            ),
            (
                "signal_acknowledgments",
                """
                    CREATE TABLE IF NOT EXISTS signal_acknowledgments (
                        signal_id TEXT NOT NULL,
                        step_run_id TEXT NOT NULL,
                        acknowledged_at TIMESTAMP NOT NULL,
                        PRIMARY KEY (signal_id, step_run_id)
                    )
                """,
            ),
        ):
            await self._db.execute(ddl)


# Explicit column list for hook reads. The table is keyed (run_id, hook_id), so
# its physical column order puts run_id first; _row_to_hook expects this order.
_HOOK_COLUMNS = (
    "hook_id, run_id, token, created_at, received_at, expires_at, status, payload, metadata"
)


class SQLiteStorageBackend(StorageBackend):
    """
    SQLite storage backend using aiosqlite for async operations.

    All workflow data is stored in a single SQLite database file with proper
    indexes for efficient querying.
    """

    # Subscriptions do not persist stream_run_id: unscoped streams only.
    supports_scoped_stream_subscriptions = False

    def __init__(self, db_path: str = "./pyworkflow_data/pyworkflow.db"):
        """
        Initialize SQLite storage backend.

        Args:
            db_path: Path to SQLite database file (will be created if doesn't exist)
        """
        self.db_path = Path(db_path)
        # Ensure parent directory exists (created 0700; refuses another user's)
        if str(db_path) != ":memory:":
            ensure_private_dir(self.db_path.parent)
        self._db: aiosqlite.Connection | None = None
        self._initialized = False

    async def connect(self) -> None:
        """Initialize connection and create tables if needed."""
        if self._db is None:
            if str(self.db_path) != ":memory:":
                # Create the database file 0600 before SQLite opens it; SQLite
                # gives its -wal/-shm/-journal files the database file's mode.
                ensure_private_file(self.db_path)
            self._db = await aiosqlite.connect(str(self.db_path))
            # Enable foreign keys
            await self._db.execute("PRAGMA foreign_keys = ON")
            await self._db.commit()

        if not self._initialized:
            await self._initialize_schema()
            self._initialized = True

    async def disconnect(self) -> None:
        """Close database connection."""
        if self._db:
            await self._db.close()
            self._db = None
            self._initialized = False

    async def _initialize_schema(self) -> None:
        """Bring the schema to the latest migration.

        Migrations are the only place schema DDL lives: a fresh database gets the
        latest baseline migration, an existing one its pending migrations.
        """
        if not self._db:
            await self.connect()

        # At this point self._db is guaranteed to be set
        assert self._db is not None
        runner = SQLiteMigrationRunner(self._db)
        await runner.run_migrations()

    def _ensure_connected(self) -> aiosqlite.Connection:
        """Ensure database is connected."""
        if not self._db:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._db

    # Workflow Run Operations

    async def create_run(self, run: WorkflowRun) -> None:
        """Create a new workflow run record."""
        db = self._ensure_connected()

        await db.execute(
            """
            INSERT INTO workflow_runs (
                run_id, workflow_name, status, created_at, updated_at, started_at,
                completed_at, input_args, input_kwargs, result, error, idempotency_key,
                max_duration, metadata, recovery_attempts, max_recovery_attempts,
                recover_on_worker_loss, parent_run_id, nesting_depth,
                continued_from_run_id, continued_to_run_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.run_id,
                run.workflow_name,
                run.status.value,
                run.created_at.isoformat(),
                run.updated_at.isoformat(),
                run.started_at.isoformat() if run.started_at else None,
                run.completed_at.isoformat() if run.completed_at else None,
                run.input_args,
                run.input_kwargs,
                run.result,
                run.error,
                run.idempotency_key,
                run.max_duration,
                json.dumps(run.context),
                run.recovery_attempts,
                run.max_recovery_attempts,
                1 if run.recover_on_worker_loss else 0,
                run.parent_run_id,
                run.nesting_depth,
                run.continued_from_run_id,
                run.continued_to_run_id,
            ),
        )
        await db.commit()

    async def get_run(self, run_id: str) -> WorkflowRun | None:
        """Retrieve a workflow run by ID."""
        db = self._ensure_connected()

        async with db.execute("SELECT * FROM workflow_runs WHERE run_id = ?", (run_id,)) as cursor:
            row = await cursor.fetchone()

        if not row:
            return None

        return self._row_to_workflow_run(row)

    async def get_run_by_idempotency_key(self, key: str) -> WorkflowRun | None:
        """Retrieve a workflow run by idempotency key."""
        db = self._ensure_connected()

        async with db.execute(
            "SELECT * FROM workflow_runs WHERE idempotency_key = ?", (key,)
        ) as cursor:
            row = await cursor.fetchone()

        if not row:
            return None

        return self._row_to_workflow_run(row)

    async def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        """Update workflow run status."""
        db = self._ensure_connected()

        now = datetime.now(UTC).isoformat()
        completed_at = now if status == RunStatus.COMPLETED else None

        # Build dynamic query
        updates = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status.value, now]

        if result is not None:
            updates.append("result = ?")
            params.append(result)

        if error is not None:
            updates.append("error = ?")
            params.append(error)

        if completed_at:
            updates.append("completed_at = ?")
            params.append(completed_at)

        params.append(run_id)

        await db.execute(
            f"UPDATE workflow_runs SET {', '.join(updates)} WHERE run_id = ?",
            tuple(params),
        )
        await db.commit()

    async def update_run_recovery_attempts(
        self,
        run_id: str,
        recovery_attempts: int,
    ) -> None:
        """Update the recovery attempts counter for a workflow run."""
        db = self._ensure_connected()

        await db.execute(
            """
            UPDATE workflow_runs
            SET recovery_attempts = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (recovery_attempts, datetime.now(UTC).isoformat(), run_id),
        )
        await db.commit()

    async def update_run_context(
        self,
        run_id: str,
        context: dict,
    ) -> None:
        """Update the step context for a workflow run."""
        db = self._ensure_connected()

        await db.execute(
            """
            UPDATE workflow_runs
            SET metadata = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (json.dumps(context), datetime.now(UTC).isoformat(), run_id),
        )
        await db.commit()

    async def get_run_context(self, run_id: str) -> dict:
        """Get the current step context for a workflow run."""
        run = await self.get_run(run_id)
        return run.context if run else {}

    async def list_runs(
        self,
        query: str | None = None,
        status: RunStatus | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[WorkflowRun], str | None]:
        """List workflow runs with optional filtering and pagination.

        Note: the returned WorkflowRun objects are *summaries* — the heavy payload columns
        (input_args, input_kwargs, result, metadata) are NOT fetched and carry placeholder
        defaults. Use get_run() when the full payload is required. See issue #482.
        """
        limit, _ = clamp_list_page(limit)
        db = self._ensure_connected()

        conditions = []
        params: list[Any] = []

        if cursor:
            # Keyset pagination on (created_at, run_id) — created_at is not unique, so paginating on
            # it alone would skip/duplicate rows sharing a timestamp. SQLite supports row-value
            # comparison (>= 3.15). See issue #482.
            conditions.append(
                "(created_at, run_id) < "
                "(SELECT created_at, run_id FROM workflow_runs WHERE run_id = ?)"
            )
            params.append(cursor)

        if query:
            # The user's % and _ match literally
            conditions.append("(workflow_name LIKE ? ESCAPE '!' OR input_kwargs LIKE ? ESCAPE '!')")
            search_param = f"%{escape_like(query)}%"
            params.extend([search_param, search_param])

        if status:
            conditions.append("status = ?")
            params.append(status.value)

        if start_time:
            conditions.append("created_at >= ?")
            params.append(start_time.isoformat())

        if end_time:
            conditions.append("created_at < ?")
            params.append(end_time.isoformat())

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit + 1)  # Fetch one extra to determine if there are more

        sql = f"""
            SELECT {RUN_SUMMARY_COLUMNS} FROM workflow_runs
            {where_clause}
            ORDER BY created_at DESC, run_id DESC
            LIMIT ?
        """

        async with db.execute(sql, tuple(params)) as db_cursor:
            rows = list(await db_cursor.fetchall())

        has_more = len(rows) > limit
        if has_more:
            rows = rows[:limit]

        runs = [self._row_to_workflow_run_summary(row) for row in rows]
        next_cursor = runs[-1].run_id if runs and has_more else None

        return runs, next_cursor

    # Event Log Operations

    async def record_event(self, event: Event) -> None:
        """Record an event to the append-only event log."""
        db = self._ensure_connected()

        # Extract step_id from event data for indexed column
        step_id = event.data.get("step_id") if event.data else None

        # Get next sequence number
        async with db.execute(
            "SELECT COALESCE(MAX(sequence), -1) + 1 FROM events WHERE run_id = ?",
            (event.run_id,),
        ) as cursor:
            row = await cursor.fetchone()
            sequence = row[0] if row else 0

        await db.execute(
            """
            INSERT INTO events (event_id, run_id, sequence, type, timestamp, data, step_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.event_id,
                event.run_id,
                sequence,
                event.type.value,
                event.timestamp.isoformat(),
                json.dumps(event.data),
                step_id,
            ),
        )
        await db.commit()

    async def get_events(
        self,
        run_id: str,
        event_types: list[str] | None = None,
    ) -> list[Event]:
        """Retrieve all events for a workflow run, ordered by sequence."""
        db = self._ensure_connected()

        if event_types:
            placeholders = ",".join("?" * len(event_types))
            sql = f"""
                SELECT * FROM events
                WHERE run_id = ? AND type IN ({placeholders})
                ORDER BY sequence ASC
            """
            params = [run_id] + event_types
        else:
            sql = "SELECT * FROM events WHERE run_id = ? ORDER BY sequence ASC"
            params = [run_id]

        async with db.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()

        return [self._row_to_event(row) for row in rows]

    async def get_latest_event(
        self,
        run_id: str,
        event_type: str | None = None,
    ) -> Event | None:
        """Get the latest event for a run, optionally filtered by type."""
        db = self._ensure_connected()

        if event_type:
            sql = """
                SELECT * FROM events
                WHERE run_id = ? AND type = ?
                ORDER BY sequence DESC
                LIMIT 1
            """
            params: tuple[str, ...] = (run_id, event_type)
        else:
            sql = """
                SELECT * FROM events
                WHERE run_id = ?
                ORDER BY sequence DESC
                LIMIT 1
            """
            params = (run_id,)

        async with db.execute(sql, params) as cursor:
            row = await cursor.fetchone()

        if not row:
            return None

        return self._row_to_event(row)

    async def has_event(
        self,
        run_id: str,
        event_type: str,
        **filters: str,
    ) -> bool:
        """
        Check if an event exists using optimized indexed queries.

        When step_id is the only filter, uses a direct indexed query (O(1) lookup).
        For other filters, falls back to loading events of the type and filtering in Python.

        Args:
            run_id: Workflow run identifier
            event_type: Event type to check for
            **filters: Additional filters for event data fields

        Returns:
            True if a matching event exists, False otherwise
        """
        db = self._ensure_connected()

        # Optimized path: if only filtering by step_id, use indexed column directly
        if filters.keys() == {"step_id"}:
            step_id = str(filters["step_id"])
            async with db.execute(
                """
                SELECT 1 FROM events
                WHERE run_id = ? AND type = ? AND step_id = ?
                LIMIT 1
                """,
                (run_id, event_type, step_id),
            ) as cursor:
                row = await cursor.fetchone()
            return row is not None

        # Fallback: load events of type and filter in Python
        events = await self.get_events(run_id, event_types=[event_type])

        for event in events:
            match = True
            for key, value in filters.items():
                if str(event.data.get(key)) != str(value):
                    match = False
                    break
            if match:
                return True

        return False

    # Step Operations

    async def create_step(self, step: StepExecution) -> None:
        """Create a step execution record."""
        db = self._ensure_connected()

        # Convert schema attempt (1-based) to DB retry_count (0-based)
        retry_count = step.attempt - 1 if step.attempt > 0 else 0

        await db.execute(
            """
            INSERT INTO steps (
                step_id, run_id, step_name, status, created_at, started_at,
                completed_at, input_args, input_kwargs, result, error, retry_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                step.step_id,
                step.run_id,
                step.step_name,
                step.status.value,
                step.created_at.isoformat(),
                step.started_at.isoformat() if step.started_at else None,
                step.completed_at.isoformat() if step.completed_at else None,
                step.input_args,
                step.input_kwargs,
                step.result,
                step.error,
                retry_count,
            ),
        )
        await db.commit()

    async def get_step(self, step_id: str) -> StepExecution | None:
        """Retrieve a step execution by ID."""
        db = self._ensure_connected()

        async with db.execute("SELECT * FROM steps WHERE step_id = ?", (step_id,)) as cursor:
            row = await cursor.fetchone()

        if not row:
            return None

        return self._row_to_step_execution(row)

    async def update_step_status(
        self,
        step_id: str,
        status: str,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        """Update step execution status."""
        db = self._ensure_connected()

        updates = ["status = ?"]
        params: list[Any] = [status]

        if result is not None:
            updates.append("result = ?")
            params.append(result)

        if error is not None:
            updates.append("error = ?")
            params.append(error)

        if status == "completed":
            updates.append("completed_at = ?")
            params.append(datetime.now(UTC).isoformat())

        params.append(step_id)

        await db.execute(
            f"UPDATE steps SET {', '.join(updates)} WHERE step_id = ?",
            tuple(params),
        )
        await db.commit()

    async def list_steps(self, run_id: str) -> list[StepExecution]:
        """List all steps for a workflow run."""
        db = self._ensure_connected()

        async with db.execute(
            "SELECT * FROM steps WHERE run_id = ? ORDER BY created_at ASC",
            (run_id,),
        ) as cursor:
            rows = await cursor.fetchall()

        return [self._row_to_step_execution(row) for row in rows]

    # Hook Operations

    async def create_hook(self, hook: Hook) -> None:
        """Create a hook record."""
        db = self._ensure_connected()

        await db.execute(
            """
            INSERT INTO hooks (
                hook_id, run_id, token, created_at, received_at, expires_at,
                status, payload, metadata
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                hook.hook_id,
                hook.run_id,
                hook.token,
                hook.created_at.isoformat(),
                hook.received_at.isoformat() if hook.received_at else None,
                hook.expires_at.isoformat() if hook.expires_at else None,
                hook.status.value,
                hook.payload,
                json.dumps(hook.metadata),
            ),
        )
        await db.commit()

    async def get_hook(self, hook_id: str, run_id: str | None = None) -> Hook | None:
        """Retrieve a hook by ID (requires run_id for composite key lookup)."""
        db = self._ensure_connected()

        if run_id:
            async with db.execute(
                f"SELECT {_HOOK_COLUMNS} FROM hooks WHERE run_id = ? AND hook_id = ?",
                (run_id, hook_id),
            ) as cursor:
                row = await cursor.fetchone()
        else:
            # Deprecated: any run's hook with this id
            warn_hook_lookup_without_run_id()
            async with db.execute(
                f"SELECT {_HOOK_COLUMNS} FROM hooks WHERE hook_id = ?", (hook_id,)
            ) as cursor:
                row = await cursor.fetchone()

        if not row:
            return None

        return self._row_to_hook(row)

    async def get_hook_by_token(self, token: str) -> Hook | None:
        """Retrieve a hook by its token."""
        db = self._ensure_connected()

        async with db.execute(
            f"SELECT {_HOOK_COLUMNS} FROM hooks WHERE token = ?", (token,)
        ) as cursor:
            row = await cursor.fetchone()

        if not row:
            return None

        return self._row_to_hook(row)

    async def update_hook_status(
        self,
        hook_id: str,
        status: HookStatus,
        payload: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """Update hook status and optionally payload."""
        run_id = require_hook_run_id(run_id, "update_hook_status")
        db = self._ensure_connected()

        updates = ["status = ?"]
        params: list[Any] = [status.value]

        if payload is not None:
            updates.append("payload = ?")
            params.append(payload)

        if status == HookStatus.RECEIVED:
            updates.append("received_at = ?")
            params.append(datetime.now(UTC).isoformat())

        params.append(run_id)
        params.append(hook_id)
        await db.execute(
            f"UPDATE hooks SET {', '.join(updates)} WHERE run_id = ? AND hook_id = ?",
            tuple(params),
        )
        await db.commit()

    async def list_hooks(
        self,
        run_id: str | None = None,
        status: HookStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Hook]:
        """List hooks with optional filtering."""
        limit, offset = clamp_list_page(limit, offset)
        db = self._ensure_connected()

        conditions = []
        params: list[Any] = []

        if run_id:
            conditions.append("run_id = ?")
            params.append(run_id)

        if status:
            conditions.append("status = ?")
            params.append(status.value)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.extend([limit, offset])

        sql = f"""
            SELECT {_HOOK_COLUMNS} FROM hooks
            {where_clause}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """

        async with db.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()

        return [self._row_to_hook(row) for row in rows]

    # Atomic Status Transition

    async def try_claim_run(
        self, run_id: str, from_status: RunStatus, to_status: RunStatus
    ) -> bool:
        """Atomically transition run status using conditional UPDATE."""
        db = self._ensure_connected()

        cursor = await db.execute(
            """
            UPDATE workflow_runs
            SET status = ?, updated_at = ?
            WHERE run_id = ? AND status = ?
            """,
            (to_status.value, datetime.now(UTC).isoformat(), run_id, from_status.value),
        )
        await db.commit()

        return cursor.rowcount > 0

    # Cancellation Flag Operations

    async def set_cancellation_flag(self, run_id: str) -> None:
        """Set a cancellation flag for a workflow run."""
        db = self._ensure_connected()

        await db.execute(
            """
            INSERT OR IGNORE INTO cancellation_flags (run_id, created_at)
            VALUES (?, ?)
            """,
            (run_id, datetime.now(UTC).isoformat()),
        )
        await db.commit()

    async def check_cancellation_flag(self, run_id: str) -> bool:
        """Check if a cancellation flag is set for a workflow run."""
        db = self._ensure_connected()

        async with db.execute(
            "SELECT 1 FROM cancellation_flags WHERE run_id = ?", (run_id,)
        ) as cursor:
            row = await cursor.fetchone()

        return row is not None

    async def clear_cancellation_flag(self, run_id: str) -> None:
        """Clear the cancellation flag for a workflow run."""
        db = self._ensure_connected()

        await db.execute("DELETE FROM cancellation_flags WHERE run_id = ?", (run_id,))
        await db.commit()

    # Continue-As-New Chain Operations

    async def update_run_continuation(
        self,
        run_id: str,
        continued_to_run_id: str,
    ) -> None:
        """Update the continuation link for a workflow run."""
        db = self._ensure_connected()

        await db.execute(
            """
            UPDATE workflow_runs
            SET continued_to_run_id = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (continued_to_run_id, datetime.now(UTC).isoformat(), run_id),
        )
        await db.commit()

    async def get_workflow_chain(
        self,
        run_id: str,
    ) -> list[WorkflowRun]:
        """Get all runs in a continue-as-new chain."""
        db = self._ensure_connected()

        # Find the first run in the chain
        current_id: str | None = run_id
        while True:
            async with db.execute(
                "SELECT continued_from_run_id FROM workflow_runs WHERE run_id = ?",
                (current_id,),
            ) as cursor:
                row = await cursor.fetchone()

            if not row or not row[0]:
                break

            current_id = row[0]

        # Now collect all runs in the chain from first to last
        runs = []
        while current_id:
            run = await self.get_run(current_id)
            if not run:
                break
            runs.append(run)
            current_id = run.continued_to_run_id

        return runs

    # Child Workflow Operations

    async def get_children(
        self,
        parent_run_id: str,
        status: RunStatus | None = None,
    ) -> list[WorkflowRun]:
        """Get all child workflow runs for a parent workflow."""
        db = self._ensure_connected()

        if status:
            sql = """
                SELECT * FROM workflow_runs
                WHERE parent_run_id = ? AND status = ?
                ORDER BY created_at ASC
            """
            params: tuple[str, ...] = (parent_run_id, status.value)
        else:
            sql = """
                SELECT * FROM workflow_runs
                WHERE parent_run_id = ?
                ORDER BY created_at ASC
            """
            params = (parent_run_id,)

        async with db.execute(sql, params) as cursor:
            rows = await cursor.fetchall()

        return [self._row_to_workflow_run(row) for row in rows]

    async def get_parent(self, run_id: str) -> WorkflowRun | None:
        """Get the parent workflow run for a child workflow."""
        run = await self.get_run(run_id)
        if not run or not run.parent_run_id:
            return None

        return await self.get_run(run.parent_run_id)

    async def get_nesting_depth(self, run_id: str) -> int:
        """Get the nesting depth for a workflow."""
        run = await self.get_run(run_id)
        return run.nesting_depth if run else 0

    # Schedule Operations

    async def create_schedule(self, schedule: Schedule) -> None:
        """Create a new schedule record."""
        db = self._ensure_connected()

        # Extract spec components from the nested ScheduleSpec
        spec_value = schedule.spec.cron or schedule.spec.interval or ""
        spec_type = "cron" if schedule.spec.cron else "interval"
        timezone = schedule.spec.timezone

        await db.execute(
            """
            INSERT INTO schedules (
                schedule_id, workflow_name, spec, spec_type, timezone,
                input_args, input_kwargs, status, overlap_policy,
                next_run_time, last_run_time, running_run_ids, metadata,
                created_at, updated_at, paused_at, deleted_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                schedule.schedule_id,
                schedule.workflow_name,
                spec_value,
                spec_type,
                timezone,
                schedule.args,
                schedule.kwargs,
                schedule.status.value,
                schedule.overlap_policy.value,
                schedule.next_run_time.isoformat() if schedule.next_run_time else None,
                schedule.last_run_at.isoformat() if schedule.last_run_at else None,
                json.dumps(schedule.running_run_ids),
                json.dumps({}),  # metadata not in schema, store empty
                schedule.created_at.isoformat(),
                (
                    schedule.updated_at.isoformat()
                    if schedule.updated_at
                    else datetime.now(UTC).isoformat()
                ),
                None,  # paused_at - derived from status
                None,  # deleted_at - derived from status
            ),
        )
        await db.commit()

    async def get_schedule(self, schedule_id: str) -> Schedule | None:
        """Retrieve a schedule by ID."""
        db = self._ensure_connected()

        async with db.execute(
            "SELECT * FROM schedules WHERE schedule_id = ?", (schedule_id,)
        ) as cursor:
            row = await cursor.fetchone()

        if not row:
            return None

        return self._row_to_schedule(row)

    async def update_schedule(self, schedule: Schedule) -> None:
        """Update an existing schedule."""
        db = self._ensure_connected()

        # Extract spec components from the nested ScheduleSpec
        spec_value = schedule.spec.cron or schedule.spec.interval or ""
        spec_type = "cron" if schedule.spec.cron else "interval"
        timezone = schedule.spec.timezone

        # Determine paused_at and deleted_at from status
        now = datetime.now(UTC)
        paused_at = now if schedule.status == ScheduleStatus.PAUSED else None
        deleted_at = now if schedule.status == ScheduleStatus.DELETED else None

        await db.execute(
            """
            UPDATE schedules SET
                workflow_name = ?, spec = ?, spec_type = ?, timezone = ?,
                input_args = ?, input_kwargs = ?, status = ?, overlap_policy = ?,
                next_run_time = ?, last_run_time = ?, running_run_ids = ?,
                metadata = ?, updated_at = ?, paused_at = ?, deleted_at = ?
            WHERE schedule_id = ?
            """,
            (
                schedule.workflow_name,
                spec_value,
                spec_type,
                timezone,
                schedule.args,
                schedule.kwargs,
                schedule.status.value,
                schedule.overlap_policy.value,
                schedule.next_run_time.isoformat() if schedule.next_run_time else None,
                schedule.last_run_at.isoformat() if schedule.last_run_at else None,
                json.dumps(schedule.running_run_ids),
                json.dumps({}),  # metadata not in schema, store empty
                schedule.updated_at.isoformat() if schedule.updated_at else now.isoformat(),
                paused_at.isoformat() if paused_at else None,
                deleted_at.isoformat() if deleted_at else None,
                schedule.schedule_id,
            ),
        )
        await db.commit()

    async def delete_schedule(self, schedule_id: str) -> None:
        """Mark a schedule as deleted (soft delete)."""
        db = self._ensure_connected()

        now = datetime.now(UTC)
        await db.execute(
            """
            UPDATE schedules
            SET status = ?, deleted_at = ?, updated_at = ?
            WHERE schedule_id = ?
            """,
            (ScheduleStatus.DELETED.value, now.isoformat(), now.isoformat(), schedule_id),
        )
        await db.commit()

    async def list_schedules(
        self,
        workflow_name: str | None = None,
        status: ScheduleStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Schedule]:
        """List schedules with optional filtering."""
        limit, offset = clamp_list_page(limit, offset)
        db = self._ensure_connected()

        conditions = []
        params: list[Any] = []

        if workflow_name:
            conditions.append("workflow_name = ?")
            params.append(workflow_name)

        if status:
            conditions.append("status = ?")
            params.append(status.value)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.extend([limit, offset])

        sql = f"""
            SELECT * FROM schedules
            {where_clause}
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
        """

        async with db.execute(sql, tuple(params)) as cursor:
            rows = await cursor.fetchall()

        return [self._row_to_schedule(row) for row in rows]

    async def get_due_schedules(self, now: datetime) -> list[Schedule]:
        """Get all schedules that are due to run."""
        db = self._ensure_connected()

        async with db.execute(
            """
            SELECT * FROM schedules
            WHERE status = ? AND next_run_time IS NOT NULL AND next_run_time <= ?
            ORDER BY next_run_time ASC
            """,
            (ScheduleStatus.ACTIVE.value, now.isoformat()),
        ) as cursor:
            rows = await cursor.fetchall()

        return [self._row_to_schedule(row) for row in rows]

    async def add_running_run(self, schedule_id: str, run_id: str) -> None:
        """Add a run_id to the schedule's running_run_ids list."""
        schedule = await self.get_schedule(schedule_id)
        if not schedule:
            raise ValueError(f"Schedule {schedule_id} not found")

        if run_id not in schedule.running_run_ids:
            schedule.running_run_ids.append(run_id)
            schedule.updated_at = datetime.now(UTC)
            await self.update_schedule(schedule)

    async def remove_running_run(self, schedule_id: str, run_id: str) -> None:
        """Remove a run_id from the schedule's running_run_ids list."""
        schedule = await self.get_schedule(schedule_id)
        if not schedule:
            raise ValueError(f"Schedule {schedule_id} not found")

        if run_id in schedule.running_run_ids:
            schedule.running_run_ids.remove(run_id)
            schedule.updated_at = datetime.now(UTC)
            await self.update_schedule(schedule)

    # Checkpoint Operations

    async def save_checkpoint(self, step_run_id: str, data: dict) -> None:
        """Save or update a checkpoint for a step run."""
        db = self._ensure_connected()
        now = datetime.now(UTC).isoformat()

        await db.execute(
            """
            INSERT OR REPLACE INTO checkpoints (step_run_id, data, created_at, updated_at)
            VALUES (?, ?, COALESCE(
                (SELECT created_at FROM checkpoints WHERE step_run_id = ?), ?
            ), ?)
            """,
            (step_run_id, json.dumps(data), step_run_id, now, now),
        )
        await db.commit()

    async def load_checkpoint(self, step_run_id: str) -> dict | None:
        """Load a checkpoint for a step run, or None if not found."""
        db = self._ensure_connected()

        async with db.execute(
            "SELECT data FROM checkpoints WHERE step_run_id = ?", (step_run_id,)
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return None
        return json.loads(row[0])

    async def delete_checkpoint(self, step_run_id: str) -> None:
        """Delete a checkpoint for a step run."""
        db = self._ensure_connected()

        await db.execute("DELETE FROM checkpoints WHERE step_run_id = ?", (step_run_id,))
        await db.commit()

    async def delete_old_runs(self, older_than: datetime) -> int:
        """Delete terminal runs (and all related data) updated before older_than."""
        db = self._ensure_connected()
        terminal = ("completed", "failed", "cancelled", "continued_as_new", "interrupted")
        placeholders = ",".join("?" * len(terminal))
        subq = (
            f"SELECT run_id FROM workflow_runs WHERE status IN ({placeholders}) AND updated_at < ?"
        )
        params = (*terminal, older_than.isoformat())
        cutoff_iso = older_than.isoformat()
        async with db.cursor() as cur:
            await cur.execute(f"DELETE FROM events WHERE run_id IN ({subq})", params)
            await cur.execute(f"DELETE FROM steps WHERE run_id IN ({subq})", params)
            await cur.execute(f"DELETE FROM hooks WHERE run_id IN ({subq})", params)
            await cur.execute(f"DELETE FROM cancellation_flags WHERE run_id IN ({subq})", params)
            await cur.execute(f"DELETE FROM checkpoints WHERE step_run_id IN ({subq})", params)

            # --- Stream / schedule cleanup ---
            await cur.execute(
                "DELETE FROM signals WHERE published_at < ?",
                (cutoff_iso,),
            )
            await cur.execute(
                "DELETE FROM signal_acknowledgments WHERE acknowledged_at < ?",
                (cutoff_iso,),
            )
            await cur.execute(
                "DELETE FROM stream_subscriptions WHERE status IN (?,?) AND created_at < ?",
                ("terminated", "completed", cutoff_iso),
            )
            await cur.execute(
                "DELETE FROM schedules WHERE status = 'DELETED' AND deleted_at < ?",
                (cutoff_iso,),
            )

            await cur.execute(
                f"DELETE FROM workflow_runs WHERE status IN ({placeholders}) AND updated_at < ?",
                params,
            )
            count = cur.rowcount
        await db.commit()
        return count if count is not None else 0

    # Stream Operations

    async def create_stream(self, stream_id: str, metadata: dict | None = None) -> None:
        """Create a new stream."""
        db = self._ensure_connected()
        now = datetime.now(UTC).isoformat()

        await db.execute(
            """
            INSERT INTO streams (stream_id, status, created_at, metadata)
            VALUES (?, ?, ?, ?)
            """,
            (stream_id, "active", now, json.dumps(metadata or {})),
        )
        await db.commit()

    async def get_stream(self, stream_id: str) -> dict | None:
        """Get a stream by ID."""
        db = self._ensure_connected()

        async with db.execute(
            "SELECT stream_id, status, created_at, metadata FROM streams WHERE stream_id = ?",
            (stream_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            return None
        return {
            "stream_id": row[0],
            "status": row[1],
            "created_at": row[2],
            "metadata": json.loads(row[3]) if row[3] else {},
        }

    async def publish_signal(
        self,
        signal_id: str,
        stream_id: str,
        signal_type: str,
        payload: dict,
        source_run_id: str | None = None,
        stream_run_id: str | None = None,
        metadata: dict | None = None,
    ) -> int:
        """Publish a signal to a stream."""
        db = self._ensure_connected()
        # stream_run_id is part of the signals primary key and cannot be NULL;
        # unscoped signals are stored under a placeholder (read back as unscoped).
        if not stream_run_id:
            stream_run_id = UNSCOPED_STREAM_RUN_ID
        now = datetime.now(UTC).isoformat()

        # Get next sequence number (scoped per stream_run_id)
        async with db.execute(
            "SELECT COALESCE(MAX(sequence), -1) + 1 FROM signals WHERE stream_run_id = ?",
            (stream_run_id,),
        ) as cursor:
            row = await cursor.fetchone()
            seq = row[0] if row else 0

        await db.execute(
            """
            INSERT INTO signals (signal_id, stream_id, signal_type, payload, published_at, sequence, source_run_id, stream_run_id, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signal_id,
                stream_id,
                signal_type,
                json.dumps(payload),
                now,
                seq,
                source_run_id,
                stream_run_id,
                json.dumps(metadata or {}),
            ),
        )
        await db.commit()
        return seq

    async def get_signals(
        self,
        stream_id: str,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> list[dict]:
        """Get signals from a stream after a given sequence number."""
        db = self._ensure_connected()

        async with db.execute(
            """
            SELECT signal_id, stream_id, signal_type, payload, published_at, sequence, source_run_id, stream_run_id, metadata
            FROM signals
            WHERE stream_id = ? AND sequence >= ?
            ORDER BY sequence ASC
            LIMIT ?
            """,
            (stream_id, after_sequence, limit),
        ) as cursor:
            rows = await cursor.fetchall()

        return [
            {
                "signal_id": row[0],
                "stream_id": row[1],
                "signal_type": row[2],
                "payload": json.loads(row[3]) if row[3] else {},
                "published_at": row[4],
                "sequence": row[5],
                "source_run_id": row[6],
                "stream_run_id": scope_from_storage(row[7]),
                "metadata": json.loads(row[8]) if row[8] else {},
            }
            for row in rows
        ]

    async def query_stream_signals(
        self,
        stream_id: str,
        stream_run_id: str,
        *,
        source_run_id: str | None = None,
        signal_type: str | None = None,
        after_sequence: int | None = None,
        before_sequence: int | None = None,
        last_n: int | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Query signals from a stream with rich filtering."""
        db = self._ensure_connected()

        conditions = ["stream_id = ?", "stream_run_id = ?"]
        params: list = [stream_id, stream_run_id]

        if source_run_id is not None:
            conditions.append("source_run_id = ?")
            params.append(source_run_id)

        if signal_type is not None:
            conditions.append("signal_type = ?")
            params.append(signal_type)

        if last_n is not None:
            effective_limit = min(last_n, 200)
        else:
            if after_sequence is not None:
                conditions.append("sequence >= ?")
                params.append(after_sequence)
            if before_sequence is not None:
                conditions.append("sequence <= ?")
                params.append(before_sequence)
            effective_limit = min(limit, 200)

        where = " AND ".join(conditions)
        order = "DESC" if last_n is not None else "ASC"
        params.append(effective_limit)

        query = f"""
            SELECT signal_id, stream_id, signal_type, payload,
                   published_at, sequence, source_run_id, stream_run_id, metadata
            FROM signals
            WHERE {where}
            ORDER BY sequence {order}
            LIMIT ?
        """

        async with db.execute(query, tuple(params)) as cursor:
            rows = await cursor.fetchall()

        results = [
            {
                "signal_id": row[0],
                "stream_id": row[1],
                "signal_type": row[2],
                "payload": json.loads(row[3]) if row[3] else {},
                "published_at": row[4],
                "sequence": row[5],
                "source_run_id": row[6],
                "stream_run_id": scope_from_storage(row[7]),
                "metadata": json.loads(row[8]) if row[8] else {},
            }
            for row in rows
        ]

        if last_n is not None:
            results.reverse()

        return results

    async def register_stream_subscription(
        self,
        stream_id: str,
        step_run_id: str,
        signal_types: list[str],
        stream_run_id: str | None = None,
    ) -> None:
        """Register a stream step's subscription to signal types."""
        if stream_run_id is not None:
            raise NotImplementedError(
                _SCOPED_SUBSCRIPTIONS_UNSUPPORTED.format(backend=type(self).__name__)
            )
        db = self._ensure_connected()
        now = datetime.now(UTC).isoformat()

        await db.execute(
            """
            INSERT OR REPLACE INTO stream_subscriptions (stream_id, step_run_id, signal_types, status, created_at)
            VALUES (?, ?, ?, ?, COALESCE(
                (SELECT created_at FROM stream_subscriptions WHERE stream_id = ? AND step_run_id = ?), ?
            ))
            """,
            (
                stream_id,
                step_run_id,
                json.dumps(signal_types),
                "waiting",
                stream_id,
                step_run_id,
                now,
            ),
        )
        await db.commit()

    async def get_waiting_steps(
        self,
        stream_id: str,
        signal_type: str,
        stream_run_id: str | None = None,
    ) -> list[dict]:
        """Get step_run_ids waiting for a specific signal type on a stream."""
        if stream_run_id is not None:
            # Subscriptions here are all unscoped (see register_stream_subscription),
            # so none of them belongs to a stream run.
            return []
        db = self._ensure_connected()

        async with db.execute(
            """
            SELECT stream_id, step_run_id, signal_types, status, created_at
            FROM stream_subscriptions
            WHERE stream_id = ? AND status = 'waiting'
            """,
            (stream_id,),
        ) as cursor:
            rows = await cursor.fetchall()

        result = []
        for row in rows:
            signal_types = json.loads(row[2]) if row[2] else []
            if signal_type in signal_types:
                result.append(
                    {
                        "stream_id": row[0],
                        "step_run_id": row[1],
                        "signal_types": signal_types,
                        "status": row[3],
                        "created_at": row[4],
                    }
                )
        return result

    async def update_subscription_status(
        self,
        stream_id: str,
        step_run_id: str,
        status: str,
    ) -> None:
        """Update a subscription's status."""
        db = self._ensure_connected()

        await db.execute(
            """
            UPDATE stream_subscriptions SET status = ?
            WHERE stream_id = ? AND step_run_id = ?
            """,
            (status, stream_id, step_run_id),
        )
        await db.commit()

    async def acknowledge_signal(
        self,
        signal_id: str,
        step_run_id: str,
    ) -> None:
        """Acknowledge that a signal has been processed by a step."""
        db = self._ensure_connected()
        now = datetime.now(UTC).isoformat()

        await db.execute(
            """
            INSERT OR IGNORE INTO signal_acknowledgments (signal_id, step_run_id, acknowledged_at)
            VALUES (?, ?, ?)
            """,
            (signal_id, step_run_id, now),
        )
        await db.commit()

    async def get_pending_signals(
        self,
        stream_id: str,
        step_run_id: str,
    ) -> list[dict]:
        """Get signals that arrived for a step but haven't been acknowledged."""
        db = self._ensure_connected()

        # First get the subscription to know which signal types to filter
        async with db.execute(
            "SELECT signal_types FROM stream_subscriptions WHERE stream_id = ? AND step_run_id = ?",
            (stream_id, step_run_id),
        ) as cursor:
            sub_row = await cursor.fetchone()

        if not sub_row:
            return []

        signal_types = json.loads(sub_row[0]) if sub_row[0] else []
        if not signal_types:
            return []

        placeholders = ",".join("?" * len(signal_types))
        async with db.execute(
            f"""
            SELECT s.signal_id, s.stream_id, s.signal_type, s.payload, s.published_at,
                   s.sequence, s.source_run_id, s.stream_run_id, s.metadata
            FROM signals s
            WHERE s.stream_id = ? AND s.signal_type IN ({placeholders})
              AND NOT EXISTS (
                  SELECT 1 FROM signal_acknowledgments a
                  WHERE a.signal_id = s.signal_id AND a.step_run_id = ?
              )
            ORDER BY s.sequence ASC
            """,
            (stream_id, *signal_types, step_run_id),
        ) as cursor:
            rows = await cursor.fetchall()

        return [
            {
                "signal_id": row[0],
                "stream_id": row[1],
                "signal_type": row[2],
                "payload": json.loads(row[3]) if row[3] else {},
                "published_at": row[4],
                "sequence": row[5],
                "source_run_id": row[6],
                "stream_run_id": scope_from_storage(row[7]),
                "metadata": json.loads(row[8]) if row[8] else {},
            }
            for row in rows
        ]

    # Helper methods for converting database rows to domain objects

    def _row_to_workflow_run(self, row: Any) -> WorkflowRun:
        """Convert database row to WorkflowRun object."""
        return WorkflowRun(
            run_id=row[0],
            workflow_name=row[1],
            status=RunStatus(row[2]),
            created_at=datetime.fromisoformat(row[3]),
            updated_at=datetime.fromisoformat(row[4]),
            started_at=datetime.fromisoformat(row[5]) if row[5] else None,
            completed_at=datetime.fromisoformat(row[6]) if row[6] else None,
            input_args=row[7],
            input_kwargs=row[8],
            result=row[9],
            error=row[10],
            idempotency_key=row[11],
            max_duration=row[12],
            context=json.loads(row[13]) if row[13] else {},
            recovery_attempts=row[14],
            max_recovery_attempts=row[15],
            recover_on_worker_loss=bool(row[16]),
            parent_run_id=row[17],
            nesting_depth=row[18],
            continued_from_run_id=row[19],
            continued_to_run_id=row[20],
        )

    def _row_to_workflow_run_summary(self, row: Any) -> WorkflowRun:
        """Convert a summary row to a WorkflowRun.

        Positional mapping MUST match the order of RUN_SUMMARY_COLUMNS. The heavy payload columns
        are not selected by list_runs, so they are filled with their schema defaults. Callers
        needing the real payload must use get_run(). See issue #482.
        """
        return WorkflowRun(
            run_id=row[0],
            workflow_name=row[1],
            status=RunStatus(row[2]),
            created_at=datetime.fromisoformat(row[3]),
            updated_at=datetime.fromisoformat(row[4]),
            started_at=datetime.fromisoformat(row[5]) if row[5] else None,
            completed_at=datetime.fromisoformat(row[6]) if row[6] else None,
            input_args="[]",
            input_kwargs="{}",
            result=None,
            error=row[7],
            idempotency_key=row[8],
            max_duration=row[9],
            context={},
            recovery_attempts=row[10],
            max_recovery_attempts=row[11],
            recover_on_worker_loss=bool(row[12]),
            parent_run_id=row[13],
            nesting_depth=row[14],
            continued_from_run_id=row[15],
            continued_to_run_id=row[16],
        )

    def _row_to_event(self, row: Any) -> Event:
        """Convert database row to Event object."""
        # Column order: event_id[0], run_id[1], sequence[2], type[3], timestamp[4], data[5], step_id[6]
        return Event(
            event_id=row[0],
            run_id=row[1],
            sequence=row[2],
            type=EventType(row[3]),
            timestamp=datetime.fromisoformat(row[4]),
            data=json.loads(row[5]) if row[5] else {},
            # step_id is in row[6] but not used in Event object (it's denormalized for query optimization)
        )

    def _row_to_step_execution(self, row: Any) -> StepExecution:
        """Convert database row to StepExecution object."""
        from pyworkflow.storage.schemas import StepStatus

        # Map DB retry_count (0-based) to schema attempt (1-based)
        retry_count = row[11] if row[11] is not None else 0
        return StepExecution(
            step_id=row[0],
            run_id=row[1],
            step_name=row[2],
            status=StepStatus(row[3]),
            created_at=datetime.fromisoformat(row[4]),
            started_at=datetime.fromisoformat(row[5]) if row[5] else None,
            completed_at=datetime.fromisoformat(row[6]) if row[6] else None,
            input_args=row[7],
            input_kwargs=row[8],
            result=row[9],
            error=row[10],
            attempt=retry_count + 1,
        )

    def _row_to_hook(self, row: Any) -> Hook:
        """Convert database row to Hook object."""
        return Hook(
            hook_id=row[0],
            run_id=row[1],
            token=row[2],
            created_at=datetime.fromisoformat(row[3]),
            received_at=datetime.fromisoformat(row[4]) if row[4] else None,
            expires_at=datetime.fromisoformat(row[5]) if row[5] else None,
            status=HookStatus(row[6]),
            payload=row[7],
            metadata=json.loads(row[8]) if row[8] else {},
        )

    def _row_to_schedule(self, row: Any) -> Schedule:
        """Convert database row to Schedule object."""
        # DB columns: schedule_id[0], workflow_name[1], spec[2], spec_type[3], timezone[4],
        # input_args[5], input_kwargs[6], status[7], overlap_policy[8], next_run_time[9],
        # last_run_time[10], running_run_ids[11], metadata[12], created_at[13], updated_at[14],
        # paused_at[15], deleted_at[16]

        # Reconstruct ScheduleSpec from flattened DB columns
        spec_value = row[2]
        spec_type = row[3]
        timezone = row[4] or "UTC"

        if spec_type == "cron":
            spec = ScheduleSpec(cron=spec_value, timezone=timezone)
        else:
            spec = ScheduleSpec(interval=spec_value, timezone=timezone)

        return Schedule(
            schedule_id=row[0],
            workflow_name=row[1],
            spec=spec,
            status=ScheduleStatus(row[7]),
            args=row[5] or "[]",
            kwargs=row[6] or "{}",
            overlap_policy=OverlapPolicy(row[8]),
            created_at=datetime.fromisoformat(row[13]),
            updated_at=datetime.fromisoformat(row[14]) if row[14] else None,
            last_run_at=datetime.fromisoformat(row[10]) if row[10] else None,
            next_run_time=datetime.fromisoformat(row[9]) if row[9] else None,
            running_run_ids=json.loads(row[11]) if row[11] else [],
        )

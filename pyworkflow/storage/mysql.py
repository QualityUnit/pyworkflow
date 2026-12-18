"""
MySQL storage backend using aiomysql.

This backend stores workflow data in a MySQL database, suitable for:
- Production deployments requiring scalability
- Multi-instance deployments
- Teams familiar with MySQL/MariaDB

Provides ACID guarantees, connection pooling, and efficient querying with SQL indexes.
"""

import json
from datetime import UTC, datetime
from typing import Any

import aiomysql

from pyworkflow.engine.events import Event, EventType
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
    StepStatus,
    WorkflowRun,
)

# Columns needed by list/summary views. Excludes the heavy payload columns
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


class MySQLMigrationRunner(MigrationRunner):
    """MySQL-specific migration runner."""

    def __init__(self, pool: aiomysql.Pool, registry: MigrationRegistry | None = None) -> None:
        super().__init__(registry)
        self._pool = pool

    async def ensure_schema_versions_table(self) -> None:
        """Create schema_versions table if it doesn't exist.

        Checks the catalog first, so a started database gets no DDL at all.
        """
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = 'schema_versions'"
            )
            if await cur.fetchone():
                return
            await cur.execute("""
                CREATE TABLE IF NOT EXISTS schema_versions (
                    version INT PRIMARY KEY,
                    applied_at DATETIME(6) NOT NULL,
                    description TEXT
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """)

    async def get_current_version(self) -> int:
        """Get the highest applied migration version."""
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("SELECT COALESCE(MAX(version), 0) as version FROM schema_versions")
            row = await cur.fetchone()
            return row[0] if row else 0

    async def detect_existing_schema(self) -> bool:
        """Check if the events table exists (pre-versioning database)."""
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("""
                SELECT COUNT(*) FROM information_schema.tables
                WHERE table_schema = DATABASE() AND table_name = 'events'
            """)
            row = await cur.fetchone()
            return row[0] > 0 if row else False

    async def record_baseline_version(self, version: int, description: str) -> None:
        """Record a baseline version without running migrations."""
        async with self._pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT IGNORE INTO schema_versions (version, applied_at, description)
                VALUES (%s, %s, %s)
                """,
                (version, datetime.now(UTC), description),
            )

    async def apply_migration(self, migration: Migration) -> None:
        """Apply a migration with MySQL-specific handling."""
        async with self._pool.acquire() as conn:
            await conn.begin()
            try:
                async with conn.cursor() as cur:
                    if migration.version == 2:
                        # V2: Add step_id column to events table
                        # First check if events table exists (fresh databases won't have it yet)
                        await cur.execute("""
                            SELECT COUNT(*) FROM information_schema.tables
                            WHERE table_schema = DATABASE() AND table_name = 'events'
                        """)
                        row = await cur.fetchone()
                        table_exists = row[0] > 0 if row else False

                        if table_exists:
                            # Check if column exists first
                            await cur.execute("""
                                SELECT COUNT(*) FROM information_schema.columns
                                WHERE table_schema = DATABASE()
                                  AND table_name = 'events'
                                  AND column_name = 'step_id'
                            """)
                            row = await cur.fetchone()
                            if row[0] == 0:
                                await cur.execute(
                                    "ALTER TABLE events ADD COLUMN step_id VARCHAR(255)"
                                )

                            # Create index for optimized has_event() queries
                            # Check if index exists first
                            await cur.execute("""
                                SELECT COUNT(*) FROM information_schema.statistics
                                WHERE table_schema = DATABASE()
                                  AND table_name = 'events'
                                  AND index_name = 'idx_events_run_id_step_id_type'
                            """)
                            row = await cur.fetchone()
                            if row[0] == 0:
                                await cur.execute("""
                                    CREATE INDEX idx_events_run_id_step_id_type
                                    ON events(run_id, step_id, type)
                                """)

                            # Backfill step_id from JSON data
                            await cur.execute("""
                                UPDATE events
                                SET step_id = JSON_UNQUOTE(JSON_EXTRACT(data, '$.step_id'))
                                WHERE step_id IS NULL
                                  AND JSON_EXTRACT(data, '$.step_id') IS NOT NULL
                            """)
                        # If table doesn't exist, schema will be created with step_id column
                    elif migration.version == 3:
                        # V3: Restructure signals table — PK changes to (stream_id, stream_run_id, sequence).
                        await cur.execute("DROP TABLE IF EXISTS signal_acknowledgments")
                        await cur.execute("DROP TABLE IF EXISTS signals")
                        await cur.execute("""
                            CREATE TABLE signals (
                                stream_run_id VARCHAR(255) NOT NULL,
                                sequence INT NOT NULL,
                                signal_id VARCHAR(255) NOT NULL,
                                stream_id VARCHAR(255) NOT NULL,
                                signal_type VARCHAR(255) NOT NULL,
                                payload LONGTEXT NOT NULL DEFAULT '{}',
                                published_at DATETIME(6) NOT NULL,
                                source_run_id VARCHAR(255),
                                metadata LONGTEXT DEFAULT '{}',
                                PRIMARY KEY (stream_id, stream_run_id, sequence),
                                UNIQUE INDEX idx_signals_signal_id (signal_id),
                                /* stream_id is not FK-constrained — streams are code-defined */
                            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                        """)
                        await cur.execute("""
                            CREATE TABLE signal_acknowledgments (
                                signal_id VARCHAR(255) NOT NULL,
                                step_run_id VARCHAR(255) NOT NULL,
                                acknowledged_at DATETIME(6) NOT NULL,
                                PRIMARY KEY (signal_id, step_run_id)
                            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                        """)
                    elif migration.version == 8:
                        await self._v8_baseline(cur)
                    elif migration.up_func:
                        await migration.up_func(conn)
                    elif migration.up_sql and migration.up_sql != "SELECT 1":
                        await cur.execute(migration.up_sql)

                    # Record the migration
                    await cur.execute(
                        """
                        INSERT INTO schema_versions (version, applied_at, description)
                        VALUES (%s, %s, %s)
                        """,
                        (migration.version, datetime.now(UTC), migration.description),
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def _v8_baseline(self, cur: aiomysql.Cursor) -> None:
        """Migration v8 (baseline): the complete schema as of v8.

        Every statement is CREATE TABLE IF NOT EXISTS with its indexes inline,
        so an existing database only gets the tables it lacks. A fresh database
        gets everything here instead of replaying v1..v7. (The pre-v8 inline
        DDL for signals and stream_subscriptions had a trailing comma that no
        MySQL/MariaDB server accepts; it is removed here.)

        Never edit this method (CI enforces it): change the schema with a new
        migration.
        """
        for _name, ddl in (
            (
                "workflow_runs",
                """
                CREATE TABLE IF NOT EXISTS workflow_runs (
                    run_id VARCHAR(255) PRIMARY KEY,
                    workflow_name VARCHAR(255) NOT NULL,
                    status VARCHAR(50) NOT NULL,
                    created_at DATETIME(6) NOT NULL,
                    updated_at DATETIME(6) NOT NULL,
                    started_at DATETIME(6),
                    completed_at DATETIME(6),
                    input_args LONGTEXT NOT NULL DEFAULT '[]',
                    input_kwargs LONGTEXT NOT NULL DEFAULT '{}',
                    result LONGTEXT,
                    error LONGTEXT,
                    idempotency_key VARCHAR(255),
                    max_duration VARCHAR(255),
                    metadata LONGTEXT DEFAULT '{}',
                    recovery_attempts INT DEFAULT 0,
                    max_recovery_attempts INT DEFAULT 3,
                    recover_on_worker_loss BOOLEAN DEFAULT TRUE,
                    parent_run_id VARCHAR(255),
                    nesting_depth INT DEFAULT 0,
                    continued_from_run_id VARCHAR(255),
                    continued_to_run_id VARCHAR(255),
                    INDEX idx_runs_status (status),
                    INDEX idx_runs_workflow_name (workflow_name),
                    INDEX idx_runs_created_at (created_at DESC),
                    INDEX idx_runs_created_at_run_id (created_at DESC, run_id DESC),
                    UNIQUE INDEX idx_runs_idempotency_key (idempotency_key),
                    INDEX idx_runs_parent_run_id (parent_run_id),
                    FOREIGN KEY (parent_run_id) REFERENCES workflow_runs(run_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "events",
                """
                CREATE TABLE IF NOT EXISTS events (
                    event_id VARCHAR(255) PRIMARY KEY,
                    run_id VARCHAR(255) NOT NULL,
                    sequence INT NOT NULL,
                    type VARCHAR(100) NOT NULL,
                    timestamp DATETIME(6) NOT NULL,
                    data LONGTEXT NOT NULL DEFAULT '{}',
                    step_id VARCHAR(255),
                    INDEX idx_events_run_id_sequence (run_id, sequence),
                    INDEX idx_events_run_id_type (run_id, type),
                    INDEX idx_events_run_id_step_id_type (run_id, step_id, type),
                    FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "steps",
                """
                CREATE TABLE IF NOT EXISTS steps (
                    step_id VARCHAR(255) PRIMARY KEY,
                    run_id VARCHAR(255) NOT NULL,
                    step_name VARCHAR(255) NOT NULL,
                    status VARCHAR(50) NOT NULL,
                    created_at DATETIME(6) NOT NULL,
                    started_at DATETIME(6),
                    completed_at DATETIME(6),
                    input_args LONGTEXT NOT NULL DEFAULT '[]',
                    input_kwargs LONGTEXT NOT NULL DEFAULT '{}',
                    result LONGTEXT,
                    error LONGTEXT,
                    retry_count INT DEFAULT 0,
                    INDEX idx_steps_run_id (run_id),
                    FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "hooks",
                """
                CREATE TABLE IF NOT EXISTS hooks (
                    run_id VARCHAR(255) NOT NULL,
                    hook_id VARCHAR(255) NOT NULL,
                    token VARCHAR(255) UNIQUE NOT NULL,
                    created_at DATETIME(6) NOT NULL,
                    received_at DATETIME(6),
                    expires_at DATETIME(6),
                    status VARCHAR(50) NOT NULL,
                    payload LONGTEXT,
                    metadata LONGTEXT DEFAULT '{}',
                    PRIMARY KEY (run_id, hook_id),
                    UNIQUE INDEX idx_hooks_token (token),
                    INDEX idx_hooks_run_id (run_id),
                    INDEX idx_hooks_status (status),
                    FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "schedules",
                """
                CREATE TABLE IF NOT EXISTS schedules (
                    schedule_id VARCHAR(255) PRIMARY KEY,
                    workflow_name VARCHAR(255) NOT NULL,
                    spec LONGTEXT NOT NULL,
                    spec_type VARCHAR(50) NOT NULL,
                    timezone VARCHAR(100),
                    input_args LONGTEXT NOT NULL DEFAULT '[]',
                    input_kwargs LONGTEXT NOT NULL DEFAULT '{}',
                    status VARCHAR(50) NOT NULL,
                    overlap_policy VARCHAR(50) NOT NULL,
                    next_run_time DATETIME(6),
                    last_run_time DATETIME(6),
                    running_run_ids LONGTEXT DEFAULT '[]',
                    metadata LONGTEXT DEFAULT '{}',
                    created_at DATETIME(6) NOT NULL,
                    updated_at DATETIME(6) NOT NULL,
                    paused_at DATETIME(6),
                    deleted_at DATETIME(6),
                    INDEX idx_schedules_status (status),
                    INDEX idx_schedules_next_run_time (next_run_time),
                    INDEX idx_schedules_workflow_name (workflow_name)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "cancellation_flags",
                """
                CREATE TABLE IF NOT EXISTS cancellation_flags (
                    run_id VARCHAR(255) PRIMARY KEY,
                    created_at DATETIME(6) NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES workflow_runs(run_id) ON DELETE CASCADE
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "checkpoints",
                """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    step_run_id VARCHAR(255) PRIMARY KEY,
                    data LONGTEXT NOT NULL,
                    created_at DATETIME(6) NOT NULL,
                    updated_at DATETIME(6) NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "streams",
                """
                CREATE TABLE IF NOT EXISTS streams (
                    stream_id VARCHAR(255) PRIMARY KEY,
                    status VARCHAR(50) NOT NULL DEFAULT 'active',
                    created_at DATETIME(6) NOT NULL,
                    metadata LONGTEXT DEFAULT '{}'
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "signals",
                """
                CREATE TABLE IF NOT EXISTS signals (
                    stream_run_id VARCHAR(255) NOT NULL,
                    sequence INT NOT NULL,
                    signal_id VARCHAR(255) NOT NULL,
                    stream_id VARCHAR(255) NOT NULL,
                    signal_type VARCHAR(255) NOT NULL,
                    payload LONGTEXT NOT NULL DEFAULT '{}',
                    published_at DATETIME(6) NOT NULL,
                    source_run_id VARCHAR(255),
                    metadata LONGTEXT DEFAULT '{}',
                    PRIMARY KEY (stream_id, stream_run_id, sequence),
                    UNIQUE INDEX idx_signals_signal_id (signal_id)
                    /* stream_id is not FK-constrained — streams are code-defined */
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "stream_subscriptions",
                """
                CREATE TABLE IF NOT EXISTS stream_subscriptions (
                    stream_id VARCHAR(255) NOT NULL,
                    step_run_id VARCHAR(255) NOT NULL,
                    signal_types LONGTEXT NOT NULL DEFAULT '[]',
                    status VARCHAR(50) NOT NULL DEFAULT 'waiting',
                    created_at DATETIME(6) NOT NULL,
                    PRIMARY KEY (stream_id, step_run_id),
                    INDEX idx_subscriptions_status (stream_id, status)
                    /* stream_id is not FK-constrained — streams are code-defined */
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
            (
                "signal_acknowledgments",
                """
                CREATE TABLE IF NOT EXISTS signal_acknowledgments (
                    signal_id VARCHAR(255) NOT NULL,
                    step_run_id VARCHAR(255) NOT NULL,
                    acknowledged_at DATETIME(6) NOT NULL,
                    PRIMARY KEY (signal_id, step_run_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """,
            ),
        ):
            await cur.execute(ddl)


class MySQLStorageBackend(StorageBackend):
    """
    MySQL storage backend using aiomysql for async operations.

    All workflow data is stored in a MySQL database with proper
    indexes for efficient querying and connection pooling for performance.
    """

    # Subscriptions do not persist stream_run_id: unscoped streams only.
    supports_scoped_stream_subscriptions = False

    def __init__(
        self,
        dsn: str | None = None,
        host: str = "localhost",
        port: int = 3306,
        user: str = "pyworkflow",
        password: str = "",
        database: str = "pyworkflow",
        min_pool_size: int = 1,
        max_pool_size: int = 10,
    ):
        """
        Initialize MySQL storage backend.

        Args:
            dsn: Connection string (not commonly used with aiomysql)
            host: Database host (used if dsn not provided)
            port: Database port (used if dsn not provided)
            user: Database user (used if dsn not provided)
            password: Database password (used if dsn not provided)
            database: Database name (used if dsn not provided)
            min_pool_size: Minimum connections in pool
            max_pool_size: Maximum connections in pool
        """
        self.dsn = dsn
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self.min_pool_size = min_pool_size
        self.max_pool_size = max_pool_size
        self._pool: aiomysql.Pool | None = None
        self._initialized = False

    async def connect(self) -> None:
        """Initialize connection pool and create tables if needed."""
        if self._pool is None:
            self._pool = await aiomysql.create_pool(
                host=self.host,
                port=self.port,
                user=self.user,
                password=self.password,
                db=self.database,
                minsize=self.min_pool_size,
                maxsize=self.max_pool_size,
                autocommit=True,
            )

        if not self._initialized:
            await self._initialize_schema()
            self._initialized = True

    async def disconnect(self) -> None:
        """Close connection pool."""
        if self._pool:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None
            self._initialized = False

    async def _initialize_schema(self) -> None:
        """Bring the schema to the latest migration.

        Migrations are the only place schema DDL lives: a fresh database gets the
        latest baseline migration, an existing one its pending migrations.
        """
        if not self._pool:
            await self.connect()

        pool = self._ensure_connected()
        runner = MySQLMigrationRunner(pool)
        await runner.run_migrations()

    def _ensure_connected(self) -> aiomysql.Pool:
        """Ensure database pool is connected."""
        if not self._pool:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._pool

    # Workflow Run Operations

    async def create_run(self, run: WorkflowRun) -> None:
        """Create a new workflow run record."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO workflow_runs (
                    run_id, workflow_name, status, created_at, updated_at, started_at,
                    completed_at, input_args, input_kwargs, result, error, idempotency_key,
                    max_duration, metadata, recovery_attempts, max_recovery_attempts,
                    recover_on_worker_loss, parent_run_id, nesting_depth,
                    continued_from_run_id, continued_to_run_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    run.run_id,
                    run.workflow_name,
                    run.status.value,
                    run.created_at,
                    run.updated_at,
                    run.started_at,
                    run.completed_at,
                    run.input_args,
                    run.input_kwargs,
                    run.result,
                    run.error,
                    run.idempotency_key,
                    run.max_duration,
                    json.dumps(run.context),
                    run.recovery_attempts,
                    run.max_recovery_attempts,
                    run.recover_on_worker_loss,
                    run.parent_run_id,
                    run.nesting_depth,
                    run.continued_from_run_id,
                    run.continued_to_run_id,
                ),
            )

    async def get_run(self, run_id: str) -> WorkflowRun | None:
        """Retrieve a workflow run by ID."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT * FROM workflow_runs WHERE run_id = %s", (run_id,))
            row = await cur.fetchone()

        if not row:
            return None

        return self._row_to_workflow_run(row)

    async def get_run_by_idempotency_key(self, key: str) -> WorkflowRun | None:
        """Retrieve a workflow run by idempotency key."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT * FROM workflow_runs WHERE idempotency_key = %s", (key,))
            row = await cur.fetchone()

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
        pool = self._ensure_connected()

        now = datetime.now(UTC)
        completed_at = now if status == RunStatus.COMPLETED else None

        # Build dynamic query
        updates = ["status = %s", "updated_at = %s"]
        params: list[Any] = [status.value, now]

        if result is not None:
            updates.append("result = %s")
            params.append(result)

        if error is not None:
            updates.append("error = %s")
            params.append(error)

        if completed_at:
            updates.append("completed_at = %s")
            params.append(completed_at)

        params.append(run_id)

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                f"UPDATE workflow_runs SET {', '.join(updates)} WHERE run_id = %s",
                tuple(params),
            )

    async def update_run_recovery_attempts(
        self,
        run_id: str,
        recovery_attempts: int,
    ) -> None:
        """Update the recovery attempts counter for a workflow run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    UPDATE workflow_runs
                    SET recovery_attempts = %s, updated_at = %s
                    WHERE run_id = %s
                    """,
                (recovery_attempts, datetime.now(UTC), run_id),
            )

    async def update_run_context(
        self,
        run_id: str,
        context: dict,
    ) -> None:
        """Update the step context for a workflow run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    UPDATE workflow_runs
                    SET metadata = %s, updated_at = %s
                    WHERE run_id = %s
                    """,
                (json.dumps(context), datetime.now(UTC), run_id),
            )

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
        pool = self._ensure_connected()

        conditions = []
        params: list[Any] = []

        if cursor:
            # Keyset pagination on (created_at, run_id) — created_at is not unique, so paginating on
            # it alone would skip/duplicate rows sharing a timestamp. See issue #482.
            conditions.append(
                "(created_at, run_id) < "
                "(SELECT created_at, run_id FROM workflow_runs WHERE run_id = %s)"
            )
            params.append(cursor)

        if query:
            # The user's % and _ match literally
            conditions.append(
                "(workflow_name LIKE %s ESCAPE '!' OR input_kwargs LIKE %s ESCAPE '!')"
            )
            search_param = f"%{escape_like(query)}%"
            params.extend([search_param, search_param])

        if status:
            conditions.append("status = %s")
            params.append(status.value)

        if start_time:
            conditions.append("created_at >= %s")
            params.append(start_time)

        if end_time:
            conditions.append("created_at < %s")
            params.append(end_time)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit + 1)  # Fetch one extra to determine if there are more

        sql = f"""
            SELECT {RUN_SUMMARY_COLUMNS} FROM workflow_runs
            {where_clause}
            ORDER BY created_at DESC, run_id DESC
            LIMIT %s
        """

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()

        has_more = len(rows) > limit
        if has_more:
            rows = rows[:limit]

        runs = [self._row_to_workflow_run_summary(row) for row in rows]
        next_cursor = runs[-1].run_id if runs and has_more else None

        return runs, next_cursor

    # Event Log Operations

    async def record_event(self, event: Event) -> None:
        """Record an event to the append-only event log."""
        pool = self._ensure_connected()

        # Extract step_id from event data for indexed column
        step_id = event.data.get("step_id") if event.data else None

        async with pool.acquire() as conn:
            # Use transaction for atomic sequence assignment
            await conn.begin()
            try:
                async with conn.cursor() as cur:
                    # Get next sequence number
                    await cur.execute(
                        "SELECT COALESCE(MAX(sequence), -1) + 1 FROM events WHERE run_id = %s",
                        (event.run_id,),
                    )
                    row = await cur.fetchone()
                    sequence = row[0] if row else 0

                    await cur.execute(
                        """
                        INSERT INTO events (event_id, run_id, sequence, type, timestamp, data, step_id)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            event.event_id,
                            event.run_id,
                            sequence,
                            event.type.value,
                            event.timestamp,
                            json.dumps(event.data),
                            step_id,
                        ),
                    )
                await conn.commit()
            except Exception:
                await conn.rollback()
                raise

    async def get_events(
        self,
        run_id: str,
        event_types: list[str] | None = None,
    ) -> list[Event]:
        """Retrieve all events for a workflow run, ordered by sequence."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            if event_types:
                placeholders = ", ".join(["%s"] * len(event_types))
                await cur.execute(
                    f"""
                        SELECT * FROM events
                        WHERE run_id = %s AND type IN ({placeholders})
                        ORDER BY sequence ASC
                        """,
                    (run_id, *event_types),
                )
            else:
                await cur.execute(
                    "SELECT * FROM events WHERE run_id = %s ORDER BY sequence ASC",
                    (run_id,),
                )
            rows = await cur.fetchall()

        return [self._row_to_event(row) for row in rows]

    async def get_latest_event(
        self,
        run_id: str,
        event_type: str | None = None,
    ) -> Event | None:
        """Get the latest event for a run, optionally filtered by type."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            if event_type:
                await cur.execute(
                    """
                        SELECT * FROM events
                        WHERE run_id = %s AND type = %s
                        ORDER BY sequence DESC
                        LIMIT 1
                        """,
                    (run_id, event_type),
                )
            else:
                await cur.execute(
                    """
                        SELECT * FROM events
                        WHERE run_id = %s
                        ORDER BY sequence DESC
                        LIMIT 1
                        """,
                    (run_id,),
                )
            row = await cur.fetchone()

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
        pool = self._ensure_connected()

        # Optimized path: if only filtering by step_id, use indexed column directly
        if filters.keys() == {"step_id"}:
            step_id = str(filters["step_id"])
            async with pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT 1 FROM events
                    WHERE run_id = %s AND type = %s AND step_id = %s
                    LIMIT 1
                    """,
                    (run_id, event_type, step_id),
                )
                row = await cur.fetchone()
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
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT INTO steps (
                        step_id, run_id, step_name, status, created_at, started_at,
                        completed_at, input_args, input_kwargs, result, error, retry_count
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                (
                    step.step_id,
                    step.run_id,
                    step.step_name,
                    step.status.value,
                    step.created_at,
                    step.started_at,
                    step.completed_at,
                    step.input_args,
                    step.input_kwargs,
                    step.result,
                    step.error,
                    step.attempt,
                ),
            )

    async def get_step(self, step_id: str) -> StepExecution | None:
        """Retrieve a step execution by ID."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT * FROM steps WHERE step_id = %s", (step_id,))
            row = await cur.fetchone()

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
        pool = self._ensure_connected()

        updates = ["status = %s"]
        params: list[Any] = [status]

        if result is not None:
            updates.append("result = %s")
            params.append(result)

        if error is not None:
            updates.append("error = %s")
            params.append(error)

        if status == "completed":
            updates.append("completed_at = %s")
            params.append(datetime.now(UTC))

        params.append(step_id)

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                f"UPDATE steps SET {', '.join(updates)} WHERE step_id = %s",
                tuple(params),
            )

    async def list_steps(self, run_id: str) -> list[StepExecution]:
        """List all steps for a workflow run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT * FROM steps WHERE run_id = %s ORDER BY created_at ASC",
                (run_id,),
            )
            rows = await cur.fetchall()

        return [self._row_to_step_execution(row) for row in rows]

    # Hook Operations

    async def create_hook(self, hook: Hook) -> None:
        """Create a hook record."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT INTO hooks (
                        hook_id, run_id, token, created_at, received_at, expires_at,
                        status, payload, metadata
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                (
                    hook.hook_id,
                    hook.run_id,
                    hook.token,
                    hook.created_at,
                    hook.received_at,
                    hook.expires_at,
                    hook.status.value,
                    hook.payload,
                    json.dumps(hook.metadata),
                ),
            )

    async def get_hook(self, hook_id: str, run_id: str | None = None) -> Hook | None:
        """Retrieve a hook by ID (requires run_id for composite key lookup)."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            if run_id:
                await cur.execute(
                    "SELECT * FROM hooks WHERE run_id = %s AND hook_id = %s",
                    (run_id, hook_id),
                )
            else:
                # Deprecated: any run's hook with this id
                warn_hook_lookup_without_run_id()
                await cur.execute("SELECT * FROM hooks WHERE hook_id = %s", (hook_id,))
            row = await cur.fetchone()

        if not row:
            return None

        return self._row_to_hook(row)

    async def get_hook_by_token(self, token: str) -> Hook | None:
        """Retrieve a hook by its token."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT * FROM hooks WHERE token = %s", (token,))
            row = await cur.fetchone()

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
        pool = self._ensure_connected()

        updates = ["status = %s"]
        params: list[Any] = [status.value]

        if payload is not None:
            updates.append("payload = %s")
            params.append(payload)

        if status == HookStatus.RECEIVED:
            updates.append("received_at = %s")
            params.append(datetime.now(UTC))

        params.append(run_id)
        params.append(hook_id)
        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                f"UPDATE hooks SET {', '.join(updates)} WHERE run_id = %s AND hook_id = %s",
                tuple(params),
            )

    async def list_hooks(
        self,
        run_id: str | None = None,
        status: HookStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Hook]:
        """List hooks with optional filtering."""
        limit, offset = clamp_list_page(limit, offset)
        pool = self._ensure_connected()

        conditions = []
        params: list[Any] = []

        if run_id:
            conditions.append("run_id = %s")
            params.append(run_id)

        if status:
            conditions.append("status = %s")
            params.append(status.value)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.extend([limit, offset])

        sql = f"""
            SELECT * FROM hooks
            {where_clause}
            ORDER BY created_at DESC
            LIMIT %s OFFSET %s
        """

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()

        return [self._row_to_hook(row) for row in rows]

    # Atomic Status Transition

    async def try_claim_run(
        self, run_id: str, from_status: RunStatus, to_status: RunStatus
    ) -> bool:
        """Atomically transition run status using conditional UPDATE."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE workflow_runs
                SET status = %s, updated_at = %s
                WHERE run_id = %s AND status = %s
                """,
                (to_status.value, datetime.now(UTC), run_id, from_status.value),
            )

            return cur.rowcount > 0

    # Cancellation Flag Operations

    async def set_cancellation_flag(self, run_id: str) -> None:
        """Set a cancellation flag for a workflow run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT IGNORE INTO cancellation_flags (run_id, created_at)
                    VALUES (%s, %s)
                    """,
                (run_id, datetime.now(UTC)),
            )

    async def check_cancellation_flag(self, run_id: str) -> bool:
        """Check if a cancellation flag is set for a workflow run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("SELECT 1 FROM cancellation_flags WHERE run_id = %s", (run_id,))
            row = await cur.fetchone()

        return row is not None

    async def clear_cancellation_flag(self, run_id: str) -> None:
        """Clear the cancellation flag for a workflow run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM cancellation_flags WHERE run_id = %s", (run_id,))

    # Checkpoint Operations

    async def save_checkpoint(self, step_run_id: str, data: dict) -> None:
        """Save or update a checkpoint for a step run."""
        pool = self._ensure_connected()
        now = datetime.now(UTC)

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT INTO checkpoints (step_run_id, data, created_at, updated_at)
                    VALUES (%s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE data = VALUES(data), updated_at = VALUES(updated_at)
                    """,
                (step_run_id, json.dumps(data), now, now),
            )

    async def load_checkpoint(self, step_run_id: str) -> dict | None:
        """Load a checkpoint for a step run, or return None if not found."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("SELECT data FROM checkpoints WHERE step_run_id = %s", (step_run_id,))
            row = await cur.fetchone()

        if row is None:
            return None
        return json.loads(row[0])

    async def delete_checkpoint(self, step_run_id: str) -> None:
        """Delete a checkpoint for a step run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute("DELETE FROM checkpoints WHERE step_run_id = %s", (step_run_id,))

    # Continue-As-New Chain Operations

    async def update_run_continuation(
        self,
        run_id: str,
        continued_to_run_id: str,
    ) -> None:
        """Update the continuation link for a workflow run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    UPDATE workflow_runs
                    SET continued_to_run_id = %s, updated_at = %s
                    WHERE run_id = %s
                    """,
                (continued_to_run_id, datetime.now(UTC), run_id),
            )

    async def get_workflow_chain(
        self,
        run_id: str,
    ) -> list[WorkflowRun]:
        """Get all runs in a continue-as-new chain."""
        pool = self._ensure_connected()

        # Find the first run in the chain
        current_id: str | None = run_id
        async with pool.acquire() as conn, conn.cursor() as cur:
            while True:
                await cur.execute(
                    "SELECT continued_from_run_id FROM workflow_runs WHERE run_id = %s",
                    (current_id,),
                )
                row = await cur.fetchone()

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
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            if status:
                await cur.execute(
                    """
                        SELECT * FROM workflow_runs
                        WHERE parent_run_id = %s AND status = %s
                        ORDER BY created_at ASC
                        """,
                    (parent_run_id, status.value),
                )
            else:
                await cur.execute(
                    """
                        SELECT * FROM workflow_runs
                        WHERE parent_run_id = %s
                        ORDER BY created_at ASC
                        """,
                    (parent_run_id,),
                )
            rows = await cur.fetchall()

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
        pool = self._ensure_connected()

        # Derive spec_type from the ScheduleSpec
        spec_type = (
            "cron" if schedule.spec.cron else ("interval" if schedule.spec.interval else "calendar")
        )

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT INTO schedules (
                        schedule_id, workflow_name, spec, spec_type, timezone,
                        input_args, input_kwargs, status, overlap_policy,
                        next_run_time, last_run_time, running_run_ids, metadata,
                        created_at, updated_at, paused_at, deleted_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                (
                    schedule.schedule_id,
                    schedule.workflow_name,
                    json.dumps(schedule.spec.to_dict()),
                    spec_type,
                    schedule.spec.timezone,
                    schedule.args,
                    schedule.kwargs,
                    schedule.status.value,
                    schedule.overlap_policy.value,
                    schedule.next_run_time,
                    schedule.last_run_at,
                    json.dumps(schedule.running_run_ids),
                    "{}",  # metadata - not in current dataclass
                    schedule.created_at,
                    schedule.updated_at,
                    None,  # paused_at - not in current dataclass
                    None,  # deleted_at - not in current dataclass
                ),
            )

    async def get_schedule(self, schedule_id: str) -> Schedule | None:
        """Retrieve a schedule by ID."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute("SELECT * FROM schedules WHERE schedule_id = %s", (schedule_id,))
            row = await cur.fetchone()

        if not row:
            return None

        return self._row_to_schedule(row)

    async def update_schedule(self, schedule: Schedule) -> None:
        """Update an existing schedule."""
        pool = self._ensure_connected()

        # Derive spec_type from the ScheduleSpec
        spec_type = (
            "cron" if schedule.spec.cron else ("interval" if schedule.spec.interval else "calendar")
        )

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    UPDATE schedules SET
                        workflow_name = %s, spec = %s, spec_type = %s, timezone = %s,
                        input_args = %s, input_kwargs = %s, status = %s, overlap_policy = %s,
                        next_run_time = %s, last_run_time = %s, running_run_ids = %s,
                        metadata = %s, updated_at = %s, paused_at = %s, deleted_at = %s
                    WHERE schedule_id = %s
                    """,
                (
                    schedule.workflow_name,
                    json.dumps(schedule.spec.to_dict()),
                    spec_type,
                    schedule.spec.timezone,
                    schedule.args,
                    schedule.kwargs,
                    schedule.status.value,
                    schedule.overlap_policy.value,
                    schedule.next_run_time,
                    schedule.last_run_at,
                    json.dumps(schedule.running_run_ids),
                    "{}",  # metadata - not in current dataclass
                    schedule.updated_at,
                    None,  # paused_at - not in current dataclass
                    None,  # deleted_at - not in current dataclass
                    schedule.schedule_id,
                ),
            )

    async def delete_schedule(self, schedule_id: str) -> None:
        """Mark a schedule as deleted (soft delete)."""
        pool = self._ensure_connected()

        now = datetime.now(UTC)
        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    UPDATE schedules
                    SET status = %s, deleted_at = %s, updated_at = %s
                    WHERE schedule_id = %s
                    """,
                (ScheduleStatus.DELETED.value, now, now, schedule_id),
            )

    async def list_schedules(
        self,
        workflow_name: str | None = None,
        status: ScheduleStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Schedule]:
        """List schedules with optional filtering."""
        limit, offset = clamp_list_page(limit, offset)
        pool = self._ensure_connected()

        conditions = []
        params: list[Any] = []

        if workflow_name:
            conditions.append("workflow_name = %s")
            params.append(workflow_name)

        if status:
            conditions.append("status = %s")
            params.append(status.value)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.extend([limit, offset])

        sql = f"""
            SELECT * FROM schedules
            {where_clause}
            ORDER BY created_at DESC
            LIMIT %s OFFSET %s
        """

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(sql, tuple(params))
            rows = await cur.fetchall()

        return [self._row_to_schedule(row) for row in rows]

    async def get_due_schedules(self, now: datetime) -> list[Schedule]:
        """Get all schedules that are due to run."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                """
                    SELECT * FROM schedules
                    WHERE status = %s AND next_run_time IS NOT NULL AND next_run_time <= %s
                    ORDER BY next_run_time ASC
                    """,
                (ScheduleStatus.ACTIVE.value, now),
            )
            rows = await cur.fetchall()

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

    async def delete_old_runs(self, older_than: datetime) -> int:
        """Delete terminal runs (and all related data) updated before older_than."""
        pool = self._ensure_connected()
        terminal = ("completed", "failed", "cancelled", "continued_as_new", "interrupted")
        placeholders = ",".join("%s" * len(terminal))
        subq = (
            f"SELECT run_id FROM workflow_runs WHERE status IN ({placeholders}) AND updated_at < %s"
        )
        params = (*terminal, older_than)
        async with pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(f"DELETE FROM events WHERE run_id IN ({subq})", params)
                step_subq = f"SELECT step_id FROM steps WHERE run_id IN ({subq})"
                await cur.execute(
                    f"DELETE FROM checkpoints WHERE step_run_id IN ({step_subq})", params
                )
                await cur.execute(f"DELETE FROM steps WHERE run_id IN ({subq})", params)
                await cur.execute(f"DELETE FROM hooks WHERE run_id IN ({subq})", params)
                await cur.execute(
                    f"DELETE FROM cancellation_flags WHERE run_id IN ({subq})", params
                )

                # --- Stream / schedule cleanup ---
                await cur.execute(
                    "DELETE FROM signals WHERE published_at < %s",
                    (older_than,),
                )
                await cur.execute(
                    "DELETE FROM signal_acknowledgments WHERE acknowledged_at < %s",
                    (older_than,),
                )
                await cur.execute(
                    "DELETE FROM stream_subscriptions WHERE status IN (%s,%s) AND created_at < %s",
                    ("terminated", "completed", older_than),
                )
                await cur.execute(
                    "DELETE FROM schedules WHERE status = 'DELETED' AND deleted_at < %s",
                    (older_than,),
                )

                await cur.execute(
                    f"DELETE FROM workflow_runs WHERE status IN ({placeholders}) AND updated_at < %s",
                    params,
                )
                count = cur.rowcount
            await conn.commit()
        return count if count is not None else 0

    # Helper methods for converting database rows to domain objects

    def _row_to_workflow_run(self, row: dict) -> WorkflowRun:
        """Convert database row to WorkflowRun object."""
        return WorkflowRun(
            run_id=row["run_id"],
            workflow_name=row["workflow_name"],
            status=RunStatus(row["status"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            input_args=row["input_args"],
            input_kwargs=row["input_kwargs"],
            result=row["result"],
            error=row["error"],
            idempotency_key=row["idempotency_key"],
            max_duration=row["max_duration"],
            context=json.loads(row["metadata"]) if row["metadata"] else {},
            recovery_attempts=row["recovery_attempts"],
            max_recovery_attempts=row["max_recovery_attempts"],
            recover_on_worker_loss=bool(row["recover_on_worker_loss"]),
            parent_run_id=row["parent_run_id"],
            nesting_depth=row["nesting_depth"],
            continued_from_run_id=row["continued_from_run_id"],
            continued_to_run_id=row["continued_to_run_id"],
        )

    def _row_to_workflow_run_summary(self, row: dict) -> WorkflowRun:
        """Convert a summary row (RUN_SUMMARY_COLUMNS) to a WorkflowRun.

        Heavy payload columns are not selected by list_runs, so they are filled with their schema
        defaults. Callers needing the real payload must use get_run(). See issue #482.
        """
        return WorkflowRun(
            run_id=row["run_id"],
            workflow_name=row["workflow_name"],
            status=RunStatus(row["status"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            input_args="[]",
            input_kwargs="{}",
            result=None,
            error=row["error"],
            idempotency_key=row["idempotency_key"],
            max_duration=row["max_duration"],
            context={},
            recovery_attempts=row["recovery_attempts"],
            max_recovery_attempts=row["max_recovery_attempts"],
            recover_on_worker_loss=bool(row["recover_on_worker_loss"]),
            parent_run_id=row["parent_run_id"],
            nesting_depth=row["nesting_depth"],
            continued_from_run_id=row["continued_from_run_id"],
            continued_to_run_id=row["continued_to_run_id"],
        )

    def _row_to_event(self, row: dict) -> Event:
        """Convert database row to Event object."""
        return Event(
            event_id=row["event_id"],
            run_id=row["run_id"],
            sequence=row["sequence"],
            type=EventType(row["type"]),
            timestamp=row["timestamp"],
            data=json.loads(row["data"]) if row["data"] else {},
        )

    def _row_to_step_execution(self, row: dict) -> StepExecution:
        """Convert database row to StepExecution object."""
        return StepExecution(
            step_id=row["step_id"],
            run_id=row["run_id"],
            step_name=row["step_name"],
            status=StepStatus(row["status"]),
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            input_args=row["input_args"],
            input_kwargs=row["input_kwargs"],
            result=row["result"],
            error=row["error"],
            attempt=row["retry_count"] or 1,
        )

    def _row_to_hook(self, row: dict) -> Hook:
        """Convert database row to Hook object."""
        return Hook(
            hook_id=row["hook_id"],
            run_id=row["run_id"],
            token=row["token"],
            created_at=row["created_at"],
            received_at=row["received_at"],
            expires_at=row["expires_at"],
            status=HookStatus(row["status"]),
            payload=row["payload"],
            metadata=json.loads(row["metadata"]) if row["metadata"] else {},
        )

    def _row_to_schedule(self, row: dict) -> Schedule:
        """Convert database row to Schedule object."""
        # Parse the spec from JSON and create ScheduleSpec
        spec_data = json.loads(row["spec"]) if row["spec"] else {}
        spec = ScheduleSpec.from_dict(spec_data)

        return Schedule(
            schedule_id=row["schedule_id"],
            workflow_name=row["workflow_name"],
            spec=spec,
            status=ScheduleStatus(row["status"]),
            args=row["input_args"],
            kwargs=row["input_kwargs"],
            overlap_policy=OverlapPolicy(row["overlap_policy"]),
            next_run_time=row["next_run_time"],
            last_run_at=row["last_run_time"],
            running_run_ids=json.loads(row["running_run_ids"]) if row["running_run_ids"] else [],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # Stream Operations

    async def create_stream(self, stream_id: str, metadata: dict | None = None) -> None:
        """Create a new stream."""
        pool = self._ensure_connected()
        now = datetime.now(UTC)

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT INTO streams (stream_id, status, created_at, metadata)
                    VALUES (%s, %s, %s, %s)
                    """,
                (stream_id, "active", now, json.dumps(metadata or {})),
            )

    async def get_stream(self, stream_id: str) -> dict | None:
        """Get a stream by ID."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT stream_id, status, created_at, metadata FROM streams WHERE stream_id = %s",
                (stream_id,),
            )
            row = await cur.fetchone()

        if row is None:
            return None
        return {
            "stream_id": row[0],
            "status": row[1],
            "created_at": row[2].isoformat() if row[2] else None,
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
        pool = self._ensure_connected()
        now = datetime.now(UTC)
        # stream_run_id is part of the signals primary key and cannot be NULL;
        # unscoped signals are stored under a placeholder (read back as unscoped).
        if not stream_run_id:
            stream_run_id = UNSCOPED_STREAM_RUN_ID

        async with pool.acquire() as conn, conn.cursor() as cur:
            # Get next sequence number (scoped per stream_run_id)
            await cur.execute(
                "SELECT COALESCE(MAX(sequence), -1) + 1 FROM signals WHERE stream_run_id = %s",
                (stream_run_id,),
            )
            row = await cur.fetchone()
            seq = row[0] if row else 0

            await cur.execute(
                """
                    INSERT INTO signals (signal_id, stream_id, signal_type, payload, published_at, sequence, source_run_id, stream_run_id, metadata)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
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
        return seq

    async def get_signals(
        self,
        stream_id: str,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> list[dict]:
        """Get signals from a stream after a given sequence number."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    SELECT signal_id, stream_id, signal_type, payload, published_at,
                           sequence, source_run_id, stream_run_id, metadata
                    FROM signals
                    WHERE stream_id = %s AND sequence >= %s
                    ORDER BY sequence ASC
                    LIMIT %s
                    """,
                (stream_id, after_sequence, limit),
            )
            rows = await cur.fetchall()

        return [
            {
                "signal_id": row[0],
                "stream_id": row[1],
                "signal_type": row[2],
                "payload": json.loads(row[3]) if row[3] else {},
                "published_at": row[4].isoformat() if row[4] else None,
                "sequence": row[5],
                "source_run_id": row[6],
                "stream_run_id": scope_from_storage(row[7]),
                "metadata": json.loads(row[8]) if row[8] else {},
            }
            for row in rows
        ]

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
        pool = self._ensure_connected()
        now = datetime.now(UTC)

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT INTO stream_subscriptions (stream_id, step_run_id, signal_types, status, created_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE signal_types = VALUES(signal_types), status = VALUES(status)
                    """,
                (stream_id, step_run_id, json.dumps(signal_types), "waiting", now),
            )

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
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    SELECT stream_id, step_run_id, signal_types, status, created_at
                    FROM stream_subscriptions
                    WHERE stream_id = %s AND status = 'waiting'
                    """,
                (stream_id,),
            )
            rows = await cur.fetchall()

        result = []
        for row in rows:
            types = json.loads(row[2]) if row[2] else []
            if signal_type in types:
                result.append(
                    {
                        "stream_id": row[0],
                        "step_run_id": row[1],
                        "signal_types": types,
                        "status": row[3],
                        "created_at": row[4].isoformat() if row[4] else None,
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
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    UPDATE stream_subscriptions SET status = %s
                    WHERE stream_id = %s AND step_run_id = %s
                    """,
                (status, stream_id, step_run_id),
            )

    async def acknowledge_signal(
        self,
        signal_id: str,
        step_run_id: str,
    ) -> None:
        """Acknowledge that a signal has been processed by a step."""
        pool = self._ensure_connected()
        now = datetime.now(UTC)

        async with pool.acquire() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                    INSERT IGNORE INTO signal_acknowledgments (signal_id, step_run_id, acknowledged_at)
                    VALUES (%s, %s, %s)
                    """,
                (signal_id, step_run_id, now),
            )

    async def get_pending_signals(
        self,
        stream_id: str,
        step_run_id: str,
    ) -> list[dict]:
        """Get signals that arrived for a step but haven't been acknowledged."""
        pool = self._ensure_connected()

        async with pool.acquire() as conn, conn.cursor() as cur:
            # Get subscription
            await cur.execute(
                "SELECT signal_types FROM stream_subscriptions WHERE stream_id = %s AND step_run_id = %s",
                (stream_id, step_run_id),
            )
            sub_row = await cur.fetchone()

            if not sub_row:
                return []

            signal_types = json.loads(sub_row[0]) if sub_row[0] else []
            if not signal_types:
                return []

            placeholders = ",".join("%s" for _ in signal_types)
            await cur.execute(
                f"""
                    SELECT s.signal_id, s.stream_id, s.signal_type, s.payload, s.published_at,
                           s.sequence, s.source_run_id, s.stream_run_id, s.metadata
                    FROM signals s
                    WHERE s.stream_id = %s AND s.signal_type IN ({placeholders})
                      AND NOT EXISTS (
                          SELECT 1 FROM signal_acknowledgments a
                          WHERE a.signal_id = s.signal_id AND a.step_run_id = %s
                      )
                    ORDER BY s.sequence ASC
                    """,
                (stream_id, *signal_types, step_run_id),
            )
            rows = await cur.fetchall()

        return [
            {
                "signal_id": row[0],
                "stream_id": row[1],
                "signal_type": row[2],
                "payload": json.loads(row[3]) if row[3] else {},
                "published_at": row[4].isoformat() if row[4] else None,
                "sequence": row[5],
                "source_run_id": row[6],
                "stream_run_id": scope_from_storage(row[7]),
                "metadata": json.loads(row[8]) if row[8] else {},
            }
            for row in rows
        ]

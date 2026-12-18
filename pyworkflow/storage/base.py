"""
Abstract base class for storage backends.

All storage implementations must implement this interface to ensure consistency
across different backends (File, Redis, SQLite, PostgreSQL).
"""

import warnings
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any

from pyworkflow.engine.events import Event
from pyworkflow.storage.schemas import (
    Hook,
    HookStatus,
    RunStatus,
    Schedule,
    ScheduleStatus,
    StepExecution,
    WorkflowRun,
)

# Value stored in a NOT NULL ``signals.stream_run_id`` column for a signal
# published without a stream-run scope. It always means "unscoped".
UNSCOPED_STREAM_RUN_ID = "__none__"


def scope_from_storage(value: Any) -> str | None:
    """Map a stored ``stream_run_id`` to its API value (``None`` = unscoped).

    Backends call this on every ``stream_run_id`` they return so the
    ``UNSCOPED_STREAM_RUN_ID`` placeholder never leaks to callers.
    """
    if value is None or value == "" or value == UNSCOPED_STREAM_RUN_ID:
        return None
    return str(value)


#: Largest page ``list_runs`` / ``list_hooks`` / ``list_schedules`` return.
#: Larger ``limit`` values are reduced to this.
MAX_LIST_LIMIT = 1000

#: Largest ``offset`` ``list_hooks`` / ``list_schedules`` accept.
MAX_LIST_OFFSET = 1_000_000


def clamp_list_page(limit: int, offset: int = 0) -> tuple[int, int]:
    """Check and bound the paging arguments of a ``list_*`` call.

    Backends call this before running a list query, so that a caller cannot
    ask for an unbounded result set (SQLite treats ``LIMIT -1`` as "no
    limit") or a huge offset scan.

    Returns:
        ``(limit, offset)`` with ``limit`` reduced to at most ``MAX_LIST_LIMIT``

    Raises:
        ValueError: If ``limit`` or ``offset`` is negative or not an integer,
            or ``offset`` exceeds ``MAX_LIST_OFFSET``
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("limit must be a non-negative integer")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if offset > MAX_LIST_OFFSET:
        raise ValueError(f"offset must be at most {MAX_LIST_OFFSET}")
    return min(limit, MAX_LIST_LIMIT), offset


def escape_like(value: str, escape: str = "!") -> str:
    """Escape ``value`` for use inside a SQL ``LIKE`` pattern.

    The escape character, ``%`` and ``_`` are prefixed with ``escape`` so they
    match literally. Use the result with ``LIKE ? ESCAPE '!'`` (or the chosen
    ``escape``) and bind it as a parameter. The default ``!`` avoids
    backslash, whose meaning inside SQL string literals differs between
    databases and server settings.
    """
    return (
        value.replace(escape, escape + escape).replace("%", escape + "%").replace("_", escape + "_")
    )


def require_hook_run_id(run_id: str | None, operation: str) -> str:
    """Return ``run_id``, or refuse a hook write that does not name its run.

    Hook ids are only unique within a run (the same workflow creates the same
    hook ids in every run), so a write keyed by ``hook_id`` alone could change
    another run's hook. Backends call this from ``update_hook_status``.

    Raises:
        ValueError: If ``run_id`` is empty
    """
    if not run_id:
        raise ValueError(
            f"{operation}() requires run_id: hook ids are only unique within a run, "
            "so a hook cannot be changed by hook_id alone"
        )
    return run_id


def warn_hook_lookup_without_run_id() -> None:
    """Warn that ``get_hook()`` was called without ``run_id`` (deprecated)."""
    warnings.warn(
        "get_hook() without run_id is deprecated and may return another run's hook "
        "with the same id; pass run_id",
        DeprecationWarning,
        stacklevel=3,
    )


class StorageBackend(ABC):
    """
    Abstract base class for workflow storage backends.

    Storage backends are responsible for:
    - Persisting workflow runs, steps
    - Managing the event log (append-only)
    - Providing query capabilities

    All methods are async to support both sync and async backends.
    """

    #: Whether the backend stores ``stream_run_id`` on stream subscriptions
    #: and can therefore keep stream runs isolated. Backends that set this to
    #: ``False`` only support unscoped streams: they refuse scoped
    #: subscriptions, and ``emit(..., broadcast=True)`` publishes a single
    #: unscoped signal on them.
    supports_scoped_stream_subscriptions: bool = True

    # Workflow Run Operations

    @abstractmethod
    async def create_run(self, run: WorkflowRun) -> None:
        """
        Create a new workflow run record.

        Args:
            run: WorkflowRun instance to persist

        Raises:
            Exception: If run_id already exists
        """
        pass

    @abstractmethod
    async def get_run(self, run_id: str) -> WorkflowRun | None:
        """
        Retrieve a workflow run by ID.

        Args:
            run_id: Unique workflow run identifier

        Returns:
            WorkflowRun if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_run_by_idempotency_key(self, key: str) -> WorkflowRun | None:
        """
        Retrieve a workflow run by idempotency key.

        Args:
            key: Idempotency key

        Returns:
            WorkflowRun if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        """
        Update workflow run status and optionally result/error.

        Args:
            run_id: Workflow run identifier
            status: New status
            result: Serialized result (if completed)
            error: Error message (if failed)
        """
        pass

    @abstractmethod
    async def update_run_recovery_attempts(
        self,
        run_id: str,
        recovery_attempts: int,
    ) -> None:
        """
        Update the recovery attempts counter for a workflow run.

        Called when a workflow is being recovered after a worker failure.

        Args:
            run_id: Workflow run identifier
            recovery_attempts: New recovery attempts count
        """
        pass

    @abstractmethod
    async def update_run_context(
        self,
        run_id: str,
        context: dict,
    ) -> None:
        """
        Update the step context for a workflow run.

        Called when set_step_context() is invoked in workflow code.
        The context is stored and can be loaded by steps running on
        remote workers.

        Args:
            run_id: Workflow run identifier
            context: Context data as a dictionary (serialized StepContext)
        """
        pass

    @abstractmethod
    async def get_run_context(self, run_id: str) -> dict:
        """
        Get the current step context for a workflow run.

        Called when a step starts execution on a remote worker to
        load the context that was set by the workflow.

        Args:
            run_id: Workflow run identifier

        Returns:
            Context data as a dictionary, or empty dict if not set
        """
        pass

    @abstractmethod
    async def list_runs(
        self,
        query: str | None = None,
        status: RunStatus | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[WorkflowRun], str | None]:
        """
        List workflow runs with optional filtering and cursor-based pagination.

        Args:
            query: Case-insensitive substring search in workflow_name and input_kwargs
            status: Filter by status
            start_time: Filter runs started at or after this time
            end_time: Filter runs started before this time
            limit: Maximum number of results (non-negative; values above
                ``MAX_LIST_LIMIT`` are reduced to it, see :func:`clamp_list_page`)
            cursor: Run ID to start after (for pagination)

        Returns:
            Tuple of (list of WorkflowRun instances, next_cursor or None if no more results)
        """
        pass

    # Event Log Operations

    @abstractmethod
    async def record_event(self, event: Event) -> None:
        """
        Record an event to the append-only event log.

        Events must be assigned a sequence number by the storage backend
        to ensure ordering.

        Args:
            event: Event to record (sequence will be assigned)
        """
        pass

    @abstractmethod
    async def get_events(
        self,
        run_id: str,
        event_types: list[str] | None = None,
    ) -> list[Event]:
        """
        Retrieve all events for a workflow run, ordered by sequence.

        Args:
            run_id: Workflow run identifier
            event_types: Optional filter by event types

        Returns:
            List of events ordered by sequence number
        """
        pass

    @abstractmethod
    async def has_event(
        self,
        run_id: str,
        event_type: str,
        **filters: str,
    ) -> bool:
        """
        Check if an event exists matching the criteria.

        This is a memory-efficient alternative to get_events() when you only
        need to check for existence. Uses SQL EXISTS queries in SQL backends
        for O(1) memory usage instead of loading all events.

        Args:
            run_id: Workflow run identifier
            event_type: Event type to check for (e.g., "step_completed")
            **filters: Additional filters to match against event data fields.
                       For example, step_id="abc" will check data->>'step_id' = 'abc'

        Returns:
            True if a matching event exists, False otherwise

        Example:
            # Check if step completed
            exists = await storage.has_event(
                run_id, "step_completed", step_id="step_123"
            )

            # Check if workflow suspended for a specific step
            exists = await storage.has_event(
                run_id, "workflow_suspended", step_id="step_123"
            )
        """
        pass

    @abstractmethod
    async def get_latest_event(
        self,
        run_id: str,
        event_type: str | None = None,
    ) -> Event | None:
        """
        Get the latest event for a run, optionally filtered by type.

        Args:
            run_id: Workflow run identifier
            event_type: Optional event type filter

        Returns:
            Latest matching event or None
        """
        pass

    # Step Operations

    @abstractmethod
    async def create_step(self, step: StepExecution) -> None:
        """
        Create a step execution record.

        Args:
            step: StepExecution instance to persist
        """
        pass

    @abstractmethod
    async def get_step(self, step_id: str) -> StepExecution | None:
        """
        Retrieve a step execution by ID.

        Args:
            step_id: Step identifier

        Returns:
            StepExecution if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_step_status(
        self,
        step_id: str,
        status: str,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        """
        Update step execution status.

        Args:
            step_id: Step identifier
            status: New status
            result: Serialized result (if completed)
            error: Error message (if failed)
        """
        pass

    @abstractmethod
    async def list_steps(self, run_id: str) -> list[StepExecution]:
        """
        List all steps for a workflow run.

        Args:
            run_id: Workflow run identifier

        Returns:
            List of StepExecution instances
        """
        pass

    # Hook Operations

    @abstractmethod
    async def create_hook(self, hook: Hook) -> None:
        """
        Create a hook record.

        Args:
            hook: Hook instance to persist
        """
        pass

    @abstractmethod
    async def get_hook(self, hook_id: str, run_id: str | None = None) -> Hook | None:
        """
        Retrieve a hook by ID.

        Hook ids are only unique within a run, so callers must pass ``run_id``.
        Calling without it is deprecated: built-in backends then warn
        (``DeprecationWarning``) and may return a hook of another run.

        Args:
            hook_id: Hook identifier
            run_id: ID of the run the hook belongs to

        Returns:
            Hook if found, None otherwise
        """
        pass

    @abstractmethod
    async def get_hook_by_token(self, token: str) -> Hook | None:
        """
        Retrieve a hook by the value stored in ``Hook.token``.

        Backends treat that value as an opaque, unique string. For hooks
        created by current releases it is the token digest
        (``hash_hook_token(token)``, ``sha256:<hex>``), never the raw token;
        for hooks created by earlier releases it is the legacy
        ``run_id:hook_id`` string.

        Args:
            token: The stored ``Hook.token`` value (token digest or legacy token)

        Returns:
            Hook if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_hook_status(
        self,
        hook_id: str,
        status: HookStatus,
        payload: str | None = None,
        run_id: str | None = None,
    ) -> None:
        """
        Update hook status and optionally payload.

        Args:
            hook_id: Hook identifier
            status: New status
            payload: JSON serialized payload (if received)
            run_id: ID of the run the hook belongs to. Required: hook ids are only
                unique within a run. The parameter keeps its ``None`` default for
                compatibility, but implementations must refuse a missing
                ``run_id`` (built-in backends raise ``ValueError`` via
                :func:`require_hook_run_id`) instead of changing hooks of other
                runs.
        """
        pass

    @abstractmethod
    async def list_hooks(
        self,
        run_id: str | None = None,
        status: HookStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Hook]:
        """
        List hooks with optional filtering.

        Args:
            run_id: Filter by workflow run ID
            status: Filter by status
            limit: Maximum number of results (non-negative; values above
                ``MAX_LIST_LIMIT`` are reduced to it, see :func:`clamp_list_page`)
            offset: Number of results to skip (0 to ``MAX_LIST_OFFSET``)

        Returns:
            List of Hook instances
        """
        pass

    # Atomic Status Transition

    async def try_claim_run(
        self, run_id: str, from_status: RunStatus, to_status: RunStatus
    ) -> bool:
        """
        Atomically transition run status if the current status matches.

        This is a compare-and-swap operation: the status is only updated
        if the current status equals `from_status`. Returns True if the
        transition was applied, False if the current status did not match
        (meaning another task already claimed this run).

        Args:
            run_id: Workflow run identifier
            from_status: Expected current status
            to_status: New status to set

        Returns:
            True if the transition succeeded, False otherwise
        """
        # Default implementation using get_run + update_run_status.
        # Backends should override with truly atomic implementations.
        run = await self.get_run(run_id)
        if not run or run.status != from_status:
            return False
        await self.update_run_status(run_id, to_status)
        return True

    # Cancellation Flag Operations

    @abstractmethod
    async def set_cancellation_flag(self, run_id: str) -> None:
        """
        Set a cancellation flag for a workflow run.

        This flag is checked by running workflows to detect cancellation
        requests. It's used when we can't directly interrupt a running
        workflow (e.g., Celery workers).

        Args:
            run_id: Workflow run identifier
        """
        pass

    @abstractmethod
    async def check_cancellation_flag(self, run_id: str) -> bool:
        """
        Check if a cancellation flag is set for a workflow run.

        Args:
            run_id: Workflow run identifier

        Returns:
            True if cancellation is requested, False otherwise
        """
        pass

    @abstractmethod
    async def clear_cancellation_flag(self, run_id: str) -> None:
        """
        Clear the cancellation flag for a workflow run.

        Called after cancellation has been processed or if cancellation
        is no longer needed.

        Args:
            run_id: Workflow run identifier
        """
        pass

    # Continue-As-New Chain Operations

    @abstractmethod
    async def update_run_continuation(
        self,
        run_id: str,
        continued_to_run_id: str,
    ) -> None:
        """
        Update the continuation link for a workflow run.

        Called when a workflow continues as new to link the current
        run to the new run.

        Args:
            run_id: Current workflow run identifier
            continued_to_run_id: New workflow run identifier
        """
        pass

    @abstractmethod
    async def get_workflow_chain(
        self,
        run_id: str,
    ) -> list[WorkflowRun]:
        """
        Get all runs in a continue-as-new chain.

        Given any run_id in a chain, returns all runs in the chain
        ordered from oldest to newest.

        Args:
            run_id: Any run ID in the chain

        Returns:
            List of WorkflowRun ordered from first to last in the chain
        """
        pass

    # Child Workflow Operations

    @abstractmethod
    async def get_children(
        self,
        parent_run_id: str,
        status: RunStatus | None = None,
    ) -> list[WorkflowRun]:
        """
        Get all child workflow runs for a parent workflow.

        Args:
            parent_run_id: Parent workflow run ID
            status: Optional filter by status

        Returns:
            List of child WorkflowRun instances
        """
        pass

    @abstractmethod
    async def get_parent(self, run_id: str) -> WorkflowRun | None:
        """
        Get the parent workflow run for a child workflow.

        Args:
            run_id: Child workflow run ID

        Returns:
            Parent WorkflowRun if exists, None if this is a root workflow
        """
        pass

    @abstractmethod
    async def get_nesting_depth(self, run_id: str) -> int:
        """
        Get the nesting depth for a workflow.

        Args:
            run_id: Workflow run ID

        Returns:
            Nesting depth (0=root, 1=child, 2=grandchild, max 3)
        """
        pass

    # Schedule Operations

    @abstractmethod
    async def create_schedule(self, schedule: Schedule) -> None:
        """
        Create a new schedule record.

        Args:
            schedule: Schedule instance to persist

        Raises:
            ValueError: If schedule_id already exists
        """
        pass

    @abstractmethod
    async def get_schedule(self, schedule_id: str) -> Schedule | None:
        """
        Retrieve a schedule by ID.

        Args:
            schedule_id: Schedule identifier

        Returns:
            Schedule if found, None otherwise
        """
        pass

    @abstractmethod
    async def update_schedule(self, schedule: Schedule) -> None:
        """
        Update an existing schedule.

        Replaces the schedule record with the provided schedule.
        The schedule_id must match an existing schedule.

        Args:
            schedule: Schedule with updated values

        Raises:
            ValueError: If schedule_id does not exist
        """
        pass

    @abstractmethod
    async def delete_schedule(self, schedule_id: str) -> None:
        """
        Mark a schedule as deleted (soft delete).

        Sets the schedule status to DELETED. The schedule record
        is preserved for audit purposes.

        Args:
            schedule_id: Schedule identifier

        Raises:
            ValueError: If schedule_id does not exist
        """
        pass

    @abstractmethod
    async def list_schedules(
        self,
        workflow_name: str | None = None,
        status: ScheduleStatus | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Schedule]:
        """
        List schedules with optional filtering.

        Args:
            workflow_name: Filter by workflow name (None = all)
            status: Filter by status (None = all)
            limit: Maximum number of results (non-negative; values above
                ``MAX_LIST_LIMIT`` are reduced to it, see :func:`clamp_list_page`)
            offset: Number of results to skip (0 to ``MAX_LIST_OFFSET``)

        Returns:
            List of Schedule instances, sorted by created_at descending
        """
        pass

    @abstractmethod
    async def get_due_schedules(self, now: datetime) -> list[Schedule]:
        """
        Get all schedules that are due to run.

        Returns schedules where:
        - status is ACTIVE
        - next_run_time is not None
        - next_run_time <= now

        Args:
            now: Current datetime

        Returns:
            List of schedules due to run, sorted by next_run_time ascending
        """
        pass

    @abstractmethod
    async def add_running_run(self, schedule_id: str, run_id: str) -> None:
        """
        Add a run_id to the schedule's running_run_ids list.

        Called when a scheduled workflow starts execution.

        Args:
            schedule_id: Schedule identifier
            run_id: Run ID to add

        Raises:
            ValueError: If schedule_id does not exist
        """
        pass

    @abstractmethod
    async def remove_running_run(self, schedule_id: str, run_id: str) -> None:
        """
        Remove a run_id from the schedule's running_run_ids list.

        Called when a scheduled workflow completes (success or failure).

        Args:
            schedule_id: Schedule identifier
            run_id: Run ID to remove

        Raises:
            ValueError: If schedule_id does not exist
        """
        pass

    # Lifecycle

    async def connect(self) -> None:
        """
        Initialize connection to storage backend.

        Override if your backend requires explicit connection setup.
        """
        pass

    async def disconnect(self) -> None:
        """
        Close connection to storage backend.

        Override if your backend requires explicit cleanup.
        """
        pass

    @abstractmethod
    async def delete_old_runs(self, older_than: datetime) -> int:
        """
        Delete workflow runs in terminal states last updated before `older_than`.

        Terminal states: COMPLETED, FAILED, CANCELLED, CONTINUED_AS_NEW, INTERRUPTED.

        Deletes the following associated data:
        - events, steps, checkpoints, hooks, cancellation_flags (by run_id)
        - signals (published_at < older_than)
        - signal_acknowledgments (acknowledged_at < older_than)
        - scheduled_signals (delivered + created_at < older_than)
        - stream_subscriptions (terminated/completed + created_at < older_than)
        - schedules (soft-deleted + deleted_at/updated_at < older_than)

        Args:
            older_than: Delete runs where updated_at < older_than

        Returns:
            Number of workflow runs deleted
        """
        pass

    # Stream Operations

    async def create_stream(self, stream_id: str, metadata: dict | None = None) -> None:
        """
        Create a new stream.

        Args:
            stream_id: Unique stream identifier
            metadata: Optional stream metadata

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def get_stream(self, stream_id: str) -> dict | None:
        """
        Get a stream by ID.

        Args:
            stream_id: Stream identifier

        Returns:
            Stream data dict if found, None otherwise

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

    # Signal Operations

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
        """
        Publish a signal to a stream. Assigns and returns a sequence number.

        Args:
            signal_id: Unique signal identifier
            stream_id: Target stream identifier
            signal_type: Signal type (e.g., "task.created")
            payload: Signal payload data
            source_run_id: Optional source workflow run ID
            stream_run_id: Optional stream run identifier for grouping signals
            metadata: Optional signal metadata

        Returns:
            Assigned sequence number

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def get_signals(
        self,
        stream_id: str,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> list[dict]:
        """
        Get signals from a stream after a given sequence number.

        Args:
            stream_id: Stream identifier
            after_sequence: Return signals with sequence > this value
            limit: Maximum number of signals to return

        Returns:
            List of signal dicts ordered by sequence

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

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
        """
        Query signals from a stream with rich filtering.

        Args:
            stream_id: Stream identifier.
            source_run_id: Filter to signals from a specific workflow run.
            stream_run_id: Filter to signals from a specific stream run.
            signal_type: Filter by signal type (e.g. ``"task.completed"``).
            after_sequence: Only include signals with ``sequence >= value``.
            before_sequence: Only include signals with ``sequence <= value``.
            last_n: Return the N most recent signals (overrides
                ``after_sequence`` and ``limit``).
            limit: Maximum number of signals to return.

        Returns:
            List of signal dicts ordered by sequence ASC.

        Raises:
            NotImplementedError: If backend doesn't support streams.
        """
        raise NotImplementedError("This storage backend does not support streams")

    # Subscription Operations

    async def register_stream_subscription(
        self,
        stream_id: str,
        step_run_id: str,
        signal_types: list[str],
        stream_run_id: str | None = None,
    ) -> None:
        """
        Register a stream step's subscription to signal types.

        Args:
            stream_id: Stream identifier
            step_run_id: The stream step's run ID
            signal_types: List of signal types to subscribe to
            stream_run_id: Stream run the subscription belongs to, or ``None``
                for an unscoped subscription. Backends must persist it: it
                is the isolation boundary between stream runs. Registering an
                existing ``(stream_id, step_run_id)`` again must keep the
                subscription's original scope, and must change nothing if
                that subscription belongs to a different stream run. A
                subscription added to a stream run that already has an owner
                (see :meth:`set_stream_parent_run_id`) belongs to that owner.

        Raises:
            NotImplementedError: If backend doesn't support streams, or (for a
                non-``None`` ``stream_run_id``) cannot persist the scope.
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def get_waiting_steps(
        self,
        stream_id: str,
        signal_type: str,
        stream_run_id: str | None = None,
    ) -> list[dict]:
        """
        Get step_run_ids waiting for a specific signal type on a stream.

        Scope is matched exactly: a ``stream_run_id`` returns only that stream
        run's subscriptions, and ``None`` returns only unscoped subscriptions
        (never "all stream runs").

        Args:
            stream_id: Stream identifier
            signal_type: Signal type to match
            stream_run_id: Stream run scope (``None`` = unscoped only)

        Returns:
            List of dicts with step subscription info, each including its
            ``stream_run_id`` (callers drop rows outside the requested scope)

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def get_subscriptions_for_stream(
        self,
        stream_id: str,
        signal_type: str,
        stream_run_id: str | None = None,
    ) -> list[dict]:
        """
        Get ALL subscriptions for a signal type on a stream, regardless of status.

        Unlike ``get_waiting_steps`` which only returns ``"waiting"``
        subscriptions, this returns subscriptions in any status (waiting,
        running, etc.).  Used to avoid creating duplicate subscriptions
        when a step is currently executing.

        Scope is matched exactly, as in :meth:`get_waiting_steps`.

        Args:
            stream_id: Stream identifier
            signal_type: Signal type to match
            stream_run_id: Stream run scope (``None`` = unscoped only)

        Returns:
            List of dicts with step subscription info, each including its
            ``stream_run_id``
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def set_subscription_result(
        self,
        stream_id: str,
        step_run_id: str,
        result: Any,
    ) -> None:
        """Persist a stream step's result payload on its subscription row.

        Returned to the parent ``@workflow`` via
        ``StreamWorkflowResult.step_results`` so it doesn't have to fish
        through checkpoints to read step output.
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def set_stream_parent_link(
        self,
        stream_id: str,
        stream_run_id: str,
        parent_run_id: str,
        parent_hook_token: str,
    ) -> None:
        """Record (parent_run_id, parent_hook_token) for a stream run so the
        stream-step dispatcher can resume the parent @workflow once the stream
        reaches a terminal aggregate state.

        ``parent_hook_token`` holds the parent hook's reference
        (``run_id:hook_id``), never a hook token with its secret.

        Must not change the owner of a stream run that another
        ``parent_run_id`` has already claimed (see
        :meth:`set_stream_parent_run_id`)."""
        raise NotImplementedError("This storage backend does not support streams")

    async def get_stream_parent_link(
        self,
        stream_id: str,
        stream_run_id: str,
    ) -> tuple[str, str] | None:
        """Return the (parent_run_id, parent_hook_token) recorded for a stream run."""
        raise NotImplementedError("This storage backend does not support streams")

    async def create_stream_run(
        self,
        stream_id: str,
        stream_run_id: str,
        parent_run_id: str,
        subscriptions: list[tuple[str, list[str]]],
    ) -> tuple[str | None, bool]:
        """Atomically create a stream run, owned by ``parent_run_id``.

        If the stream run has no subscriptions yet, registers one waiting
        subscription per ``(step_run_id, signal_types)`` already owned by
        ``parent_run_id``, so no signal can be dispatched into the stream run
        before its owner is recorded. If it already has subscriptions,
        creates nothing.

        Returns:
            ``(owner, created)``: the stream run's owner after the call
            (``None`` if an existing stream run has none recorded) and
            whether this call created the stream run.

        Optional: without it, ``run_stream_workflow`` registers the
        subscriptions and then claims the stream run in two steps.
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def set_stream_parent_run_id(
        self,
        stream_id: str,
        stream_run_id: str,
        parent_run_id: str,
    ) -> str | None:
        """Claim a stream run for the @workflow run that drives it.

        Written by ``run_stream_workflow`` after the stream run's
        subscriptions exist and before the stream body runs (the hook token
        for :meth:`set_stream_parent_link` does not exist yet). The
        dispatcher runs the stream run's steps under this identity.

        First writer wins: the owner is set atomically only if none is
        recorded yet, and is never changed afterwards.

        Returns:
            The owner recorded for the stream run after the claim (equal to
            ``parent_run_id`` if the claim succeeded or was already held),
            or ``None`` if nothing could be recorded (no subscriptions).

        Optional: backends that don't implement it make steps run under
        their own ``step_run_id``.
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def get_stream_parent_run_id(
        self,
        stream_id: str,
        stream_run_id: str,
    ) -> str | None:
        """Return the @workflow run that owns a stream run, if recorded
        (by :meth:`set_stream_parent_run_id` or :meth:`set_stream_parent_link`)."""
        raise NotImplementedError("This storage backend does not support streams")

    async def update_subscription_status(
        self,
        stream_id: str,
        step_run_id: str,
        status: str,
    ) -> None:
        """
        Update a subscription's status.

        Args:
            stream_id: Stream identifier
            step_run_id: The stream step's run ID
            status: New status. One of:
                - "waiting": ready for next signal
                - "running": currently executing lifecycle
                - "suspended": alive but waiting for an external resume condition
                  (e.g. HITL). Contributes "suspended" to the stream-workflow
                  aggregate state.
                - "terminated": permanently done; dispatcher will skip it.
                - "completed": legacy alias for "terminated".

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def get_subscription_states(
        self,
        stream_id: str,
        stream_run_id: str | None = None,
    ) -> list[dict]:
        """
        Return all subscriptions and their statuses for a stream.

        Used by the stream-workflow runtime to compute the aggregate state
        across all registered ``@stream_step``s.

        Args:
            stream_id: Stream identifier
            stream_run_id: Stream run scope; matched exactly. ``None`` returns
                every subscription on the stream across all stream runs
                (used to enumerate stream runs for an explicit broadcast).

        Returns:
            List of dicts with at least ``step_run_id``, ``status`` and
            ``stream_run_id`` keys.
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def acknowledge_signal(
        self,
        signal_id: str,
        step_run_id: str,
    ) -> None:
        """
        Acknowledge that a signal has been processed by a step.

        Args:
            signal_id: Signal identifier
            step_run_id: The step that processed the signal

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

    async def get_pending_signals(
        self,
        stream_id: str,
        step_run_id: str,
    ) -> list[dict]:
        """
        Get signals that arrived for a step but haven't been acknowledged.

        Returns unacknowledged signals of the step's subscribed types on the
        whole stream, including other stream runs; every row carries its
        ``stream_run_id`` and callers must keep only the step's own scope.

        Args:
            stream_id: Stream identifier
            step_run_id: The stream step's run ID

        Returns:
            List of unacknowledged signal dicts

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support streams")

    # Scheduled Signal Operations (for schedule_signal primitive)

    async def schedule_signal(
        self,
        *,
        stream_id: str,
        signal_type: str,
        payload: dict,
        due_at: "datetime",  # noqa: F821  (forward ref; datetime imported by backends)
        stream_run_id: str | None = None,
        metadata: dict | None = None,
    ) -> str:
        """
        Persist a signal to be emitted at ``due_at``.

        Used by the ``schedule_signal`` streams primitive for time-delayed
        signal delivery (e.g. supervisor sleep/wakeup).

        Returns:
            Opaque scheduled-signal ID.
        """
        raise NotImplementedError("This storage backend does not support scheduled signals")

    async def fetch_due_scheduled_signals(
        self,
        now: "datetime",  # noqa: F821
        limit: int = 100,
    ) -> list[dict]:
        """Return scheduled signals whose ``due_at <= now`` and not yet delivered."""
        raise NotImplementedError("This storage backend does not support scheduled signals")

    async def mark_scheduled_signal_delivered(self, sched_id: str) -> None:
        """Mark a scheduled signal as delivered so it is not emitted twice."""
        raise NotImplementedError("This storage backend does not support scheduled signals")

    # Checkpoint Operations

    async def save_checkpoint(self, step_run_id: str, data: dict) -> None:
        """
        Save checkpoint data for a stream step.

        Args:
            step_run_id: The stream step's run ID
            data: Checkpoint data to persist

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support checkpoints")

    async def load_checkpoint(self, step_run_id: str) -> dict | None:
        """
        Load checkpoint data for a stream step.

        Args:
            step_run_id: The stream step's run ID

        Returns:
            Checkpoint data dict if found, None otherwise

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support checkpoints")

    async def delete_checkpoint(self, step_run_id: str) -> None:
        """
        Delete checkpoint data for a stream step.

        Args:
            step_run_id: The stream step's run ID

        Raises:
            NotImplementedError: If backend doesn't support streams
        """
        raise NotImplementedError("This storage backend does not support checkpoints")

    async def health_check(self) -> bool:
        """
        Check if storage backend is healthy and accessible.

        Returns:
            True if healthy, False otherwise
        """
        try:
            # Simple check - try to list runs
            await self.list_runs(limit=1)  # Returns (runs, next_cursor)
            return True
        except Exception:
            return False

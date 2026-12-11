"""
emit() function for publishing signals to streams.

Signals can be emitted from workflows, steps, or externally.

Delivery is scoped by ``stream_run_id`` (see :mod:`pyworkflow.streams.scope`):
a signal only reaches subscriptions of the stream run it is scoped to. Inside
a stream-workflow body, ``init``, an ``on_signal`` callback or a stream-step
lifecycle, the current stream run is picked up from context automatically.
"""

import uuid
from typing import Any, Literal, overload

from loguru import logger
from pydantic import BaseModel

from pyworkflow.streams.scope import normalize_stream_run_id
from pyworkflow.streams.signal import Signal


@overload
async def emit(
    stream_id: str,
    signal_type: str,
    payload: Any = None,
    *,
    storage: Any = None,
    metadata: dict[str, Any] | None = None,
    stream_run_id: str | None = None,
    broadcast: Literal[False] = False,
) -> Signal: ...


@overload
async def emit(
    stream_id: str,
    signal_type: str,
    payload: Any = None,
    *,
    storage: Any = None,
    metadata: dict[str, Any] | None = None,
    stream_run_id: None = None,
    broadcast: Literal[True],
) -> list[Signal]: ...


@overload
async def emit(
    stream_id: str,
    signal_type: str,
    payload: Any = None,
    *,
    storage: Any = None,
    metadata: dict[str, Any] | None = None,
    stream_run_id: str | None = None,
    broadcast: bool,
) -> Signal | list[Signal]: ...


async def emit(
    stream_id: str,
    signal_type: str,
    payload: Any = None,
    *,
    storage: Any = None,
    metadata: dict[str, Any] | None = None,
    stream_run_id: str | None = None,
    broadcast: bool = False,
) -> Signal | list[Signal]:
    """
    Publish a signal to a stream.

    Can be called from:
    - Workflow code (auto-detects storage from context)
    - Step code (auto-detects storage from context)
    - External code (requires explicit storage parameter)

    Scoping:
    - ``stream_run_id`` given: delivered only to that stream run.
    - Omitted inside a stream-workflow body, ``init``, ``on_signal`` callback
      or stream-step lifecycle: delivered only to the current stream run.
    - Omitted anywhere else: the signal is unscoped and is delivered only to
      unscoped subscriptions, never to any stream run.
    - ``broadcast=True``: one scoped copy is published to every stream run
      that has a live subscription on this stream (plus one unscoped copy if
      unscoped subscriptions exist). Returns the list of published signals.
      Raises ``NotImplementedError`` on a backend that stores scoped
      subscriptions but cannot enumerate stream runs.

    Args:
        stream_id: Target stream identifier
        signal_type: Signal type (e.g., "task.created")
        payload: Signal payload data
        storage: Storage backend (uses configured default if not provided)
        metadata: Optional signal metadata
        stream_run_id: Explicit target stream run
        broadcast: Deliver to every stream run on the stream (explicit opt-in)

    Returns:
        The published Signal with assigned sequence number, or the list of
        published copies when ``broadcast=True``.

    Examples:
        # From a stream body / step: scoped to the current stream run
        await emit("agent_comms", "task.created", {"task_id": "t1"})

        # Externally, targeting one stream run
        await emit("agent_comms", "task.created", payload,
                   storage=my_storage, stream_run_id="job_42")

        # Intentional fan-out to every stream run
        await emit("agent_comms", "config.reloaded", {}, broadcast=True)
    """
    storage = _require_storage(storage)
    payload_data = _payload_to_data(payload)

    if broadcast:
        if stream_run_id is not None:
            raise ValueError(
                "emit(): pass either stream_run_id or broadcast=True, not both. "
                "broadcast=True already targets every stream run."
            )
        scopes = await _broadcast_scopes(stream_id, storage)
        return [
            await _publish_and_dispatch(
                stream_id=stream_id,
                signal_type=signal_type,
                payload_data=payload_data,
                storage=storage,
                metadata=metadata,
                stream_run_id=scope,
            )
            for scope in scopes
        ]

    # Resolve stream_run_id from context if not explicitly provided
    if stream_run_id is None:
        stream_run_id = _get_stream_run_id()

    return await _publish_and_dispatch(
        stream_id=stream_id,
        signal_type=signal_type,
        payload_data=payload_data,
        storage=storage,
        metadata=metadata,
        stream_run_id=normalize_stream_run_id(stream_run_id),
    )


async def emit_with_scope(
    stream_id: str,
    signal_type: str,
    payload: Any = None,
    *,
    stream_run_id: str | None,
    storage: Any = None,
    metadata: dict[str, Any] | None = None,
) -> Signal:
    """Publish a signal with exactly the given scope.

    Unlike :func:`emit`, ``stream_run_id=None`` always means unscoped: the
    current stream run is never picked up from context. Used to deliver
    signals whose scope was fixed earlier (e.g. scheduled signals).
    """
    return await _publish_and_dispatch(
        stream_id=stream_id,
        signal_type=signal_type,
        payload_data=_payload_to_data(payload),
        storage=_require_storage(storage),
        metadata=metadata,
        stream_run_id=normalize_stream_run_id(stream_run_id),
    )


def _require_storage(storage: Any) -> Any:
    if storage is None:
        storage = _resolve_storage()
    if storage is None:
        raise RuntimeError(
            "No storage backend available. "
            "Either pass storage parameter or call pyworkflow.configure(storage=...)"
        )
    return storage


def _payload_to_data(payload: Any) -> Any:
    if isinstance(payload, BaseModel):
        return payload.model_dump()
    if payload is None:
        return {}
    return payload


async def _broadcast_scopes(stream_id: str, storage: Any) -> list[str | None]:
    """Distinct scopes of the live subscriptions on a stream.

    Falls back to a single unscoped publish when nothing is subscribed yet or
    when the backend only supports unscoped subscriptions.
    """
    try:
        states = await storage.get_subscription_states(stream_id, None)
    except NotImplementedError:
        if not getattr(storage, "supports_scoped_stream_subscriptions", True):
            return [None]
        raise NotImplementedError(
            f"emit(broadcast=True) is not supported on {type(storage).__name__}: "
            "it cannot list the stream runs of a stream. Emit to each stream "
            "run with stream_run_id=... instead."
        ) from None

    scopes: list[str | None] = []
    for state in states or []:
        if state.get("status") in ("terminated", "completed"):
            continue
        scope = normalize_stream_run_id(state.get("stream_run_id"))
        if scope not in scopes:
            scopes.append(scope)
    return scopes or [None]


async def _publish_and_dispatch(
    *,
    stream_id: str,
    signal_type: str,
    payload_data: Any,
    storage: Any,
    metadata: dict[str, Any] | None,
    stream_run_id: str | None,
) -> Signal:
    """Persist one signal with a fixed scope and dispatch it."""
    # Resolve source run_id from context if available
    source_run_id = _get_source_run_id()

    # Create signal
    signal_id = f"sig_{uuid.uuid4().hex[:16]}"

    # Publish to storage
    sequence = await storage.publish_signal(
        signal_id=signal_id,
        stream_id=stream_id,
        signal_type=signal_type,
        payload=payload_data,
        source_run_id=source_run_id,
        stream_run_id=stream_run_id,
        metadata=metadata,
    )

    signal = Signal(
        signal_id=signal_id,
        stream_id=stream_id,
        signal_type=signal_type,
        payload=payload_data,
        sequence=sequence,
        source_run_id=source_run_id,
        stream_run_id=stream_run_id,
        metadata=metadata or {},
    )

    logger.info(
        f"Signal published: {signal_type} to {stream_id}",
        signal_id=signal_id,
        stream_id=stream_id,
        signal_type=signal_type,
        sequence=sequence,
    )

    # Record SIGNAL_PUBLISHED event in caller's workflow log (if in workflow context)
    if source_run_id:
        try:
            from pyworkflow.engine.events import create_signal_published_event

            event = create_signal_published_event(
                run_id=source_run_id,
                signal_id=signal_id,
                stream_id=stream_id,
                signal_type=signal_type,
            )
            await storage.record_event(event)
        except Exception:
            pass  # Non-critical: event logging is best-effort from caller context

    # Dispatch signal to waiting steps. Prefer enqueueing a celery task so
    # the parent worker (the one that called emit() from inside a workflow)
    # is not held while step lifecycles run; fall back to inline dispatch
    # for in-process / test environments where celery is unavailable.
    #
    # The InMemoryStorageBackend holds subscriptions in process-local state,
    # so a celery worker in a different process would not see them — always
    # dispatch inline for in-memory storage.
    dispatched_via_celery = False
    if storage.__class__.__name__ != "InMemoryStorageBackend":
        try:
            from pyworkflow.celery.tasks import dispatch_stream_signal_task
            from pyworkflow.storage.config import storage_to_config

            storage_config = storage_to_config(storage)
            dispatch_stream_signal_task.apply_async(
                kwargs={
                    "signal_id": signal_id,
                    "stream_id": stream_id,
                    "signal_type": signal_type,
                    "payload": payload_data,
                    "sequence": sequence,
                    "source_run_id": source_run_id,
                    "stream_run_id": stream_run_id,
                    "metadata": metadata or {},
                    "storage_config": storage_config,
                }
            )
            dispatched_via_celery = True
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[emit] celery dispatch unavailable, falling back to inline: {e}")

    if not dispatched_via_celery:
        from pyworkflow.streams.dispatcher import dispatch_signal

        await dispatch_signal(signal, storage)

    return signal


async def schedule_signal(
    *,
    stream_id: str,
    signal_type: str,
    payload: Any = None,
    delay_seconds: float,
    stream_run_id: str | None = None,
    storage: Any = None,
    metadata: dict[str, Any] | None = None,
) -> str:
    """
    Schedule a signal for future delivery.

    The signal row is persisted with a ``due_at`` timestamp; the
    :class:`StreamConsumer` polls ``fetch_due_scheduled_signals`` and calls
    :func:`emit_with_scope` on each due row.

    The scope is fixed now: ``stream_run_id`` if given, else the current
    stream run, else unscoped. Delivery never re-resolves it.

    Returns:
        The scheduled-signal ID.
    """
    from datetime import UTC, datetime, timedelta

    if storage is None:
        storage = _resolve_storage()
    if storage is None:
        raise RuntimeError(
            "No storage backend available for schedule_signal(). "
            "Either pass storage= or call pyworkflow.configure(storage=...)"
        )

    if isinstance(payload, BaseModel):
        payload_data = payload.model_dump()
    elif payload is None:
        payload_data = {}
    else:
        payload_data = payload

    if stream_run_id is None:
        stream_run_id = _get_stream_run_id()

    due_at = datetime.now(UTC) + timedelta(seconds=max(0.0, float(delay_seconds)))

    sched_id = await storage.schedule_signal(
        stream_id=stream_id,
        signal_type=signal_type,
        payload=payload_data,
        due_at=due_at,
        stream_run_id=stream_run_id,
        metadata=metadata,
    )
    logger.info(
        f"Signal scheduled: {signal_type} → {stream_id} in {delay_seconds}s",
        sched_id=sched_id,
        stream_id=stream_id,
        signal_type=signal_type,
    )
    return sched_id


def _resolve_storage() -> Any:
    """Try to resolve storage from workflow context or global config."""
    # Try workflow context first
    try:
        from pyworkflow.context import get_context, has_context

        if has_context():
            ctx = get_context()
            if hasattr(ctx, "_storage") and ctx._storage is not None:
                return ctx._storage
    except Exception:
        pass

    # Fall back to global config
    try:
        from pyworkflow.config import get_config

        config = get_config()
        return config.storage
    except Exception:
        return None


def _get_source_run_id() -> str | None:
    """Try to get the current workflow run_id from context."""
    try:
        from pyworkflow.context import get_context, has_context

        if has_context():
            ctx = get_context()
            return ctx.run_id
    except Exception:
        pass
    return None


def _get_stream_run_id() -> str | None:
    """Try to get the current stream_run_id from stream step context."""
    try:
        from pyworkflow.streams.context import get_stream_run_id

        return get_stream_run_id()
    except Exception:
        pass
    return None

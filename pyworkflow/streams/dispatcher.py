"""
Signal dispatcher for matching signals to subscribed stream steps.

When a signal is published, the dispatcher:
1. Finds all stream steps subscribed to the signal type
2. Invokes their on_signal callbacks
3. If ctx.resume() was called, triggers workflow resume
"""

import contextlib
import dataclasses
from typing import Any

from loguru import logger
from pydantic import ValidationError

from pyworkflow.core.validation import describe_validation_error
from pyworkflow.streams.registry import get_steps_for_stream, list_stream_steps
from pyworkflow.streams.scope import normalize_stream_run_id, same_scope
from pyworkflow.streams.signal import Signal
from pyworkflow.streams.step_context import StreamStepContext


async def _set_subscription_status(
    stream_id: str,
    step_run_id: str,
    status: str,
    storage: Any,
    stream_run_id: str | None = None,
) -> None:
    """Update a subscription status AND notify any in-process runtime waiter.

    Single write path for status transitions: storage + asyncio.Event.
    """
    await storage.update_subscription_status(stream_id, step_run_id, status)


async def dispatch_signal(signal: Signal, storage: Any) -> None:
    """
    Dispatch a signal to the subscribed stream steps of its stream run.

    1. Find steps subscribed to this signal_type on this stream, in the
       signal's stream run only (an unscoped signal only matches unscoped
       subscriptions)
    2. Validate payload against schema if defined
    3. Invoke on_signal callback for each
    4. If ctx.resume() was called, trigger workflow resume

    Args:
        signal: The published signal
        storage: Storage backend
    """
    scope = normalize_stream_run_id(signal.stream_run_id)
    if signal.stream_run_id != scope:
        signal = dataclasses.replace(signal, stream_run_id=scope)

    # Find waiting steps from storage. The scope filter is re-applied here so
    # a backend that ignores ``stream_run_id`` can never widen delivery.
    waiting_steps = _in_scope(
        await storage.get_waiting_steps(signal.stream_id, signal.signal_type, stream_run_id=scope),
        scope,
    )

    # Fallback: if no DB subscriptions exist, auto-register from in-memory registry.
    # Only do this if there are also no subscriptions in ANY status (e.g. "running")
    # to avoid creating duplicate subscriptions when a step is currently executing.
    all_subs: list[dict] = []
    if not waiting_steps:
        try:
            all_subs = _in_scope(
                await storage.get_subscriptions_for_stream(
                    signal.stream_id, signal.signal_type, stream_run_id=scope
                ),
                scope,
            )
        except NotImplementedError:
            all_subs = []
        if not all_subs and await _may_auto_register(signal.stream_id, scope, storage):
            waiting_steps = await _ensure_subscriptions_from_registry(
                signal.stream_id,
                signal.signal_type,
                storage,
                stream_run_id=scope,
            )

    if not waiting_steps:
        # Determine whether any subscriptions are in "running" status.
        # If so the signal is safely persisted in the signals table and
        # will be picked up by poll_inbox() (called from within the
        # running step) or by _drain_pending_signals_for_step() when the
        # step transitions back to "waiting".  Use DEBUG to avoid noisy
        # warnings for this expected scenario.
        has_running = any(s.get("status") == "running" for s in all_subs)
        bound = logger.bind(
            stream_id=signal.stream_id, signal_type=signal.signal_type, stream_run_id=scope
        )
        log_fn = bound.debug if has_running else bound.warning
        log_fn(
            f"No waiting steps for {signal.signal_type} on {signal.stream_id} "
            f"(stream_run_id={scope})"
            + (" — signal queued for running step inbox" if has_running else "")
            + (
                " — unscoped signals are only delivered to unscoped subscriptions; "
                "pass stream_run_id=... or broadcast=True to reach stream runs"
                if scope is None and not has_running
                else ""
            )
        )
        return

    logger.info(
        f"Dispatching {signal.signal_type} on {signal.stream_id} "
        f"(stream_run_id={signal.stream_run_id}) to "
        f"{[s['step_run_id'] for s in waiting_steps]}"
    )

    # Every recipient shares the signal's stream run, so its owner is looked
    # up once per dispatch.
    owner_run_id = await _lookup_owner_run_id(signal.stream_id, scope, storage)

    for step_info in waiting_steps:
        # Skip terminated subscriptions entirely (dispatcher contract).
        if step_info.get("status") in ("terminated", "completed"):
            continue
        step_run_id = step_info["step_run_id"]

        try:
            await _dispatch_to_step(signal, step_run_id, storage, owner_run_id=owner_run_id)
        except Exception as e:
            logger.bind(signal_id=signal.signal_id, step_run_id=step_run_id).error(
                f"Error dispatching signal to step {step_run_id}: {e}"
            )

    # After all step dispatches for this signal, check if the stream
    # aggregate became terminal and resume the parent @workflow via hook.
    await _maybe_resume_stream_parent(signal.stream_id, scope, storage)


def _in_scope(rows: list[dict] | None, scope: str | None) -> list[dict]:
    """Keep only subscription rows that belong to ``scope``.

    Rows without a ``stream_run_id`` key count as unscoped.
    """
    return [row for row in rows or [] if same_scope(row.get("stream_run_id"), scope)]


async def _may_auto_register(stream_id: str, scope: str | None, storage: Any) -> bool:
    """Whether the registry fallback may create subscriptions for ``scope``.

    A signal must not conjure up subscriptions (and run a step lifecycle with
    its payload) in a stream run that does not exist:

    - a scoped signal only auto-registers into a live stream run, one that
      still has an unfinished subscription (``run_stream_workflow`` creates
      them all before the body runs, so this only fills in steps added to a
      live run). Backends that cannot list a stream run's subscriptions never
      auto-register scoped subscriptions;
    - an unscoped signal never auto-registers on a stream that is driven by
      scoped stream runs.
    """
    try:
        states = await storage.get_subscription_states(stream_id, scope)
    except NotImplementedError:
        return scope is None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[dispatch_signal] could not inspect subscriptions of {stream_id}: {e}")
        return False
    if scope is not None:
        return any(
            same_scope(s.get("stream_run_id"), scope)
            and s.get("status") not in ("terminated", "completed")
            for s in states or []
        )
    return not any(normalize_stream_run_id(s.get("stream_run_id")) for s in states or [])


async def _lookup_owner_run_id(stream_id: str, scope: str | None, storage: Any) -> str | None:
    """The ``@workflow`` run that owns a stream run, as claimed by
    ``run_stream_workflow``; ``None`` if unscoped or unknown."""
    if scope is None:
        return None
    try:
        owner = await storage.get_stream_parent_run_id(stream_id, scope)
    except NotImplementedError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[dispatch_signal] parent run lookup failed for {scope}: {e}")
        return None
    return str(owner) if owner else None


async def _resolve_receiver_run_id(
    stream_id: str, step_run_id: str, scope: str | None, storage: Any
) -> str:
    """Run identity a receiving stream step executes under.

    This is the parent ``@workflow`` run that owns the step's stream run, as
    recorded by ``run_stream_workflow``; never the emitter's run. Falls back to
    the step's own ``step_run_id`` when the owner is unknown.
    """
    return await _lookup_owner_run_id(stream_id, scope, storage) or step_run_id


_UNRESOLVED: Any = object()


async def _maybe_resume_stream_parent(
    stream_id: str,
    stream_run_id: str | None,
    storage: Any,
) -> None:
    """Resume the parent @workflow via resume_hook() when the stream
    aggregate has reached a terminal (completed/suspended) state.

    No-op if no parent linkage has been recorded yet (the parent will
    self-resume from its own ``on_created`` race-check) or if the
    aggregate is still running.
    """
    if not stream_run_id or stream_run_id == "__none__":
        return
    try:
        from pyworkflow.streams.runtime import _compute_aggregate

        states = await storage.get_subscription_states(stream_id, stream_run_id)
    except NotImplementedError:
        return
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[_maybe_resume_stream_parent] aggregate read failed: {e}")
        return

    aggregate, _suspended = _compute_aggregate(states)
    if aggregate not in ("completed", "suspended"):
        return

    try:
        link = await storage.get_stream_parent_link(stream_id, stream_run_id)
    except NotImplementedError:
        return
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[_maybe_resume_stream_parent] link read failed: {e}")
        return

    if not link:
        # Parent hasn't recorded its hook token yet — its on_created
        # callback will see the terminal aggregate and self-resume.
        return

    parent_run_id, hook_ref = link
    try:
        from pyworkflow.primitives.resume_hook import parse_hook_token, resume_hook_by_id

        # The link holds the parent's hook reference ("run_id:hook_id"), written
        # by pyworkflow itself, so resume by reference rather than by token.
        hook_run_id, hook_id = parse_hook_token(hook_ref)
        if hook_run_id != parent_run_id:
            logger.warning(
                f"[_maybe_resume_stream_parent] parent link for {stream_run_id} names run "
                f"{hook_run_id}, expected {parent_run_id}; not resuming"
            )
            return
        await resume_hook_by_id(hook_run_id, hook_id, {"aggregate": aggregate}, storage=storage)
        logger.info(
            f"[_maybe_resume_stream_parent] resumed parent {parent_run_id} "
            f"(stream_run_id={stream_run_id}, aggregate={aggregate})"
        )
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[_maybe_resume_stream_parent] resume_hook failed for {parent_run_id}: {e}")


async def _dispatch_to_step(
    signal: Signal,
    step_run_id: str,
    storage: Any,
    owner_run_id: Any = _UNRESOLVED,
) -> None:
    """
    Dispatch a signal to a specific stream step.

    Args:
        signal: The signal to dispatch
        step_run_id: The target step's run ID
        storage: Storage backend
        owner_run_id: Owner of the signal's stream run if already looked up
            (``None`` = no owner); looked up here when omitted.
    """
    # Find the stream step metadata by looking up the step name
    # The step_run_id format encodes the step name
    step_meta = _find_step_metadata_for_run(step_run_id, signal.stream_id)

    if step_meta is None:
        # Still acknowledge the signal even without metadata -- even if
        # logging fails, or the signal would be redelivered forever.
        try:
            logger.bind(step_run_id=step_run_id).warning(
                f"No registered stream step found for run {step_run_id}"
            )
        finally:
            await storage.acknowledge_signal(signal.signal_id, step_run_id)
        return

    # Validate payload against schema if defined
    validated_signal = signal
    if signal.signal_type in step_meta.signal_schemas:
        schema_class = step_meta.signal_schemas[signal.signal_type]
        try:
            validated_payload = schema_class.model_validate(signal.payload)
            validated_signal = Signal(
                signal_id=signal.signal_id,
                stream_id=signal.stream_id,
                signal_type=signal.signal_type,
                payload=validated_payload,
                published_at=signal.published_at,
                sequence=signal.sequence,
                source_run_id=signal.source_run_id,
                stream_run_id=signal.stream_run_id,
                metadata=signal.metadata,
            )
        except ValidationError as e:
            # An invalid payload never becomes valid: acknowledge it even if
            # logging fails, or the signal would be redelivered forever.
            try:
                logger.bind(signal_id=signal.signal_id, signal_type=signal.signal_type).error(
                    f"Signal payload validation failed for {signal.signal_type}: "
                    f"{describe_validation_error(e)}"
                )
            finally:
                await storage.acknowledge_signal(signal.signal_id, step_run_id)
            return

    # Create StreamStepContext for the callback
    ctx = StreamStepContext(
        status="suspended",
        run_id=step_run_id,
        stream_id=signal.stream_id,
        storage=storage,
    )

    # The callback runs entirely in the receiving step's context: its stream
    # run (so emit() without an explicit target stays in that run), its
    # stream-step context (signal, checkpoint, step_run_id) and its run
    # identity -- never the emitter's or a calling lifecycle's.
    scope = signal.stream_run_id
    if owner_run_id is _UNRESOLVED:
        owner_run_id = await _lookup_owner_run_id(signal.stream_id, scope, storage)
    receiver_run_id = owner_run_id or step_run_id

    from pyworkflow.context import reset_context, set_context
    from pyworkflow.context.local import LocalContext
    from pyworkflow.streams.context import (
        _post_return_state,
        reset_stream_step_context,
        set_stream_step_context,
    )

    step_ctx_tokens = set_stream_step_context(
        step_run_id=step_run_id,
        stream_id=signal.stream_id,
        signal=validated_signal,
        storage=storage,
        stream_run_id=scope,
    )
    # terminate()/suspend()/set_result() belong to lifecycles; inside
    # on_signal they must not leak into a calling lifecycle's state.
    state_token = _post_return_state.set(None)
    wf_ctx_token = set_context(
        LocalContext(
            run_id=receiver_run_id,
            workflow_name=signal.stream_id,
            storage=storage,
            durable=False,
        )
    )
    # Invoke the on_signal callback
    callback_error: Exception | None = None
    try:
        await step_meta.on_signal(validated_signal, ctx)
    except Exception as e:
        callback_error = e
    finally:
        with contextlib.suppress(Exception):
            reset_context(wf_ctx_token)
        with contextlib.suppress(Exception):
            _post_return_state.reset(state_token)
        with contextlib.suppress(Exception):
            reset_stream_step_context(step_ctx_tokens)

    # Acknowledge signal -- before logging a callback error, so a failing log
    # call can never leave the signal pending to be redelivered forever.
    await storage.acknowledge_signal(signal.signal_id, step_run_id)

    if callback_error is not None:
        logger.bind(signal_id=signal.signal_id, step_run_id=step_run_id).error(
            f"on_signal callback error for step {step_run_id}: {callback_error}"
        )

    # Record SIGNAL_RECEIVED event
    try:
        from pyworkflow.engine.events import create_signal_received_event
        from pyworkflow.serialization.encoder import serialize

        event = create_signal_received_event(
            run_id=step_run_id,
            signal_id=signal.signal_id,
            stream_id=signal.stream_id,
            signal_type=signal.signal_type,
            payload=serialize(signal.payload),
        )
        await storage.record_event(event)
    except Exception:
        pass  # Best-effort event logging

    # Handle cancellation
    if ctx.is_cancelled:
        await _cancel_step(step_run_id, ctx.cancel_reason, storage)
        return

    # If on_signal called ctx.terminate() / ctx.suspend() without resume,
    # apply it directly (no lifecycle re-entry needed).
    if ctx.terminate_requested and not ctx.should_resume:
        with contextlib.suppress(Exception):
            await _set_subscription_status(
                signal.stream_id,
                step_run_id,
                "terminated",
                storage,
                stream_run_id=signal.stream_run_id,
            )
        return
    if ctx.suspend_requested and not ctx.should_resume:
        with contextlib.suppress(Exception):
            await _set_subscription_status(
                signal.stream_id,
                step_run_id,
                "suspended",
                storage,
                stream_run_id=signal.stream_run_id,
            )
        return

    # If resume was requested, trigger workflow resume
    if ctx.should_resume:
        await _resume_step(step_run_id, validated_signal, storage, receiver_run_id=receiver_run_id)


async def _resume_step(
    step_run_id: str,
    signal: Signal,
    storage: Any,
    receiver_run_id: str | None = None,
) -> None:
    """
    Execute a stream step's lifecycle function after on_signal called ctx.resume().

    Unlike workflow resumption, stream steps don't have a WorkflowRun record.
    Instead, we directly execute the lifecycle function with the proper
    stream step context (signal, checkpoint, storage).
    """
    from pyworkflow.streams.context import (
        _post_return_state,
        reset_stream_step_context,
        set_stream_step_context,
    )

    logger.bind(step_run_id=step_run_id, signal_type=signal.signal_type).info(
        f"Executing stream step {step_run_id}"
    )

    # Update subscription status to running (notify runtime waiter)
    await _set_subscription_status(
        signal.stream_id,
        step_run_id,
        "running",
        storage,
        stream_run_id=signal.stream_run_id,
    )

    # Find the step's lifecycle function from the registry
    step_meta = _find_step_metadata_for_run(step_run_id, signal.stream_id)
    if step_meta is None:
        logger.bind(step_run_id=step_run_id).warning(
            f"No registered stream step found for run {step_run_id}, cannot execute"
        )
        return

    # Set up stream step context so get_current_signal(), get_checkpoint(),
    # save_checkpoint() work inside the lifecycle function
    tokens = set_stream_step_context(
        step_run_id=step_run_id,
        stream_id=signal.stream_id,
        signal=signal,
        storage=storage,
        stream_run_id=signal.stream_run_id,
    )
    state_token = _post_return_state.set(None)

    # Set up a transient pyworkflow workflow context so emit() can resolve
    # source_run_id and tools that call get_context() (e.g. query_run_events)
    # see the run that owns this step's stream run. The emitter's run
    # (signal.source_run_id) is deliberately not used: it may belong to a
    # different workflow than the one this step works for.
    from pyworkflow.context import reset_context, set_context
    from pyworkflow.context.local import LocalContext

    if receiver_run_id is None:
        receiver_run_id = await _resolve_receiver_run_id(
            signal.stream_id, step_run_id, signal.stream_run_id, storage
        )
    wf_ctx = LocalContext(
        run_id=receiver_run_id,
        workflow_name=signal.stream_id,
        storage=storage,
        durable=False,
    )
    wf_ctx_token = set_context(wf_ctx)

    post_state: dict | None = None
    try:
        await step_meta.func()
        post_state = _post_return_state.get()
    except Exception as e:
        logger.bind(step_run_id=step_run_id, exc_info=True).error(
            f"Stream step lifecycle error for {step_run_id}: {e}"
        )
    finally:
        with contextlib.suppress(Exception):
            reset_context(wf_ctx_token)
        _post_return_state.reset(state_token)
        reset_stream_step_context(tokens)

    # Decide the post-return subscription status based on terminate()/suspend()
    # ContextVar writes from the lifecycle body.
    next_status = "waiting"
    if post_state is not None:
        requested = post_state.get("status")
        if requested in ("terminated", "suspended"):
            next_status = requested

    # Persist any result the lifecycle published via set_result(), so the
    # parent @workflow can read it from StreamWorkflowResult.step_results.
    if post_state is not None and "result" in post_state:
        with contextlib.suppress(Exception):
            await storage.set_subscription_result(
                signal.stream_id, step_run_id, post_state["result"]
            )

    with contextlib.suppress(Exception):
        await _set_subscription_status(
            signal.stream_id,
            step_run_id,
            next_status,
            storage,
            stream_run_id=signal.stream_run_id,
        )

    # Drain any signals that arrived while this step was running. Without
    # this, a worker that emits e.g. task.completed mid-supervisor-turn would
    # be silently dropped (no waiting subscription at delivery time, no
    # redelivery on transition back to waiting).
    if next_status == "waiting":
        with contextlib.suppress(Exception):
            await _drain_pending_signals_for_step(
                signal.stream_id, step_run_id, signal.stream_run_id, storage
            )


async def _drain_pending_signals_for_step(
    stream_id: str,
    step_run_id: str,
    stream_run_id: str | None,
    storage: Any,
) -> None:
    """Re-dispatch any unacknowledged signals for this step that were
    published while it was in ``running`` state.

    ``stream_run_id`` is the scope of the step's subscription. Only signals of
    exactly that scope are redelivered, and they keep that scope: an unscoped
    step never picks up scoped signals and vice versa.
    """
    scope = normalize_stream_run_id(stream_run_id)
    try:
        pending = await storage.get_pending_signals(stream_id, step_run_id)
    except NotImplementedError:
        return
    if not pending:
        return
    for row in pending:
        # get_pending_signals() returns every unacknowledged signal of the
        # subscribed types on the stream, across all stream runs.
        if not same_scope(row.get("stream_run_id"), scope):
            continue
        try:
            pending_signal = Signal(
                signal_id=row["signal_id"],
                stream_id=row["stream_id"],
                signal_type=row["signal_type"],
                payload=row.get("payload") or {},
                sequence=row.get("sequence", 0),
                source_run_id=row.get("source_run_id"),
                stream_run_id=scope,
                metadata=row.get("metadata") or {},
            )
            logger.info(
                f"[drain_pending] redelivering {pending_signal.signal_type} "
                f"to {step_run_id} (stream_run_id={scope})"
            )
            await dispatch_signal(pending_signal, storage)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[drain_pending] failed to redeliver {row.get('signal_id')}: {e}")


async def _cancel_step(
    step_run_id: str,
    reason: str | None,
    storage: Any,
) -> None:
    """Cancel a stream step."""
    logger.bind(step_run_id=step_run_id, reason=reason).info(
        f"Cancelling stream step {step_run_id}"
    )

    try:
        from pyworkflow.engine.events import create_stream_step_completed_event
        from pyworkflow.storage.schemas import RunStatus

        # Record completion event
        event = create_stream_step_completed_event(
            run_id=step_run_id,
            stream_id="",  # Will be filled from context
            step_name="",
            reason=f"cancelled: {reason}" if reason else "cancelled",
        )
        await storage.record_event(event)

        # Update run status
        await storage.update_run_status(step_run_id, RunStatus.CANCELLED)
    except Exception as e:
        logger.bind(step_run_id=step_run_id).error(f"Error cancelling stream step: {e}")


async def _ensure_subscriptions_from_registry(
    stream_id: str,
    signal_type: str,
    storage: Any,
    stream_run_id: str | None = None,
) -> list[dict]:
    """Auto-register DB subscriptions from the in-memory registry.

    When @stream_step decorated functions are registered in memory but
    no corresponding DB subscription exists, create one and return it
    so dispatch_signal can proceed.
    """
    import uuid

    registered_steps = get_steps_for_stream(stream_id)
    created = []

    for step_meta in registered_steps:
        if signal_type not in step_meta.signal_types:
            continue

        if stream_run_id:
            step_run_id = stream_subscription_id(step_meta.name, stream_run_id)
        else:
            step_run_id = f"stream_step_{step_meta.name}_{uuid.uuid4().hex[:12]}"

        try:
            await storage.register_stream_subscription(
                stream_id=stream_id,
                step_run_id=step_run_id,
                signal_types=step_meta.signal_types,
                stream_run_id=stream_run_id,
            )
            created.append(
                {
                    "stream_id": stream_id,
                    "step_run_id": step_run_id,
                    "signal_types": step_meta.signal_types,
                    "status": "waiting",
                    "stream_run_id": stream_run_id,
                }
            )
            logger.bind(step_run_id=step_run_id).info(
                f"Auto-registered stream subscription for step '{step_meta.name}' "
                f"on stream '{stream_id}'"
            )
        except Exception as e:
            logger.bind(stream_id=stream_id).error(
                f"Failed to auto-register subscription for step '{step_meta.name}': {e}"
            )

    if stream_run_id is None or not created:
        return created
    # Dispatch only to rows storage confirms belong to this stream run: a
    # registration that collided with another stream run's subscription ID
    # changes nothing and must not be dispatched to.
    try:
        states = await storage.get_subscription_states(stream_id, stream_run_id)
    except NotImplementedError:
        return []
    confirmed = {
        s["step_run_id"]
        for s in states or []
        if same_scope(s.get("stream_run_id"), stream_run_id) and s.get("status") == "waiting"
    }
    return [row for row in created if row["step_run_id"] in confirmed]


def stream_subscription_id(step_name: str, stream_run_id: str) -> str:
    """Subscription ID of a stream step in a stream run.

    Deterministic per (step name, stream run) so replays of the same stream
    run reuse the same subscription row instead of piling up new ones.
    """
    return f"stream_step_{step_name}_{stream_run_id}"


def _find_step_metadata_for_run(step_run_id: str, stream_id: str) -> Any:
    """Find registered stream step metadata for a given run and stream."""
    all_steps = list_stream_steps()
    for step_meta in all_steps.values():
        if step_meta.stream == stream_id:
            # Check if the step_run_id matches this step's pattern
            # step_run_ids encode the step name: "stream_step_{step_name}_{uuid}"
            if step_meta.name in step_run_id:
                return step_meta
    # Fallback: return the first step on this stream that subscribes to this signal
    for step_meta in all_steps.values():
        if step_meta.stream == stream_id:
            return step_meta
    return None

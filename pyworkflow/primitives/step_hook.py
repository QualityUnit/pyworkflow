"""
Hook primitive for use within @step functions.

Allows steps to suspend and wait for external events (human-in-the-loop,
approvals, external API callbacks), then resume with the hook payload.

Unlike workflow-level hook(), step_hook() works from within steps by:
1. Checking if the hook result is already available (replay/re-execution)
2. If not, creating a hook in storage and raising SuspensionSignal
3. On resume, the step re-executes and step_hook() returns the cached result

Usage:
    @step
    async def agent_step():
        checkpoint = await load_step_checkpoint()
        if checkpoint:
            state = checkpoint["state"]
        else:
            state = await init_agent()
            await save_step_checkpoint({"state": state})

        # Suspends step until hook is called externally
        human_input = await step_hook("human_review")
        return await process(state, human_input)
"""

import hashlib
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from loguru import logger
from pydantic import BaseModel

from pyworkflow.context import get_context, has_context
from pyworkflow.core.exceptions import SuspensionSignal
from pyworkflow.engine.events import Event, EventType
from pyworkflow.primitives.step_checkpoint import (
    get_step_hook_counter_cell,
    get_step_id,
    get_step_name,
    get_step_run_id,
)


class StepHookTimeout:
    """Sentinel returned by ``step_hook(on_timeout="return")`` when the hook expires.

    Check with ``isinstance(result, StepHookTimeout)`` or compare against the
    ``STEP_HOOK_TIMEOUT`` singleton.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "STEP_HOOK_TIMEOUT"


STEP_HOOK_TIMEOUT = StepHookTimeout()


def step_hook_id(step_id: str, name: str, index: int) -> str:
    """
    Hook id of the ``index``-th step_hook() call made by step ``step_id``.

    The id is scoped to the step: the same call of the same step gets the same
    id on every re-execution and retry, while steps that use the same hook name
    get different ids. The step id is folded in as a fixed-length digest just
    before the index, so ids of different steps cannot collide whatever the step
    ids and hook names contain, and the id stays short. The id still starts
    with ``step_hook_{name}_``.
    """
    step_digest = hashlib.sha256(step_id.encode()).hexdigest()[:16]
    return f"step_hook_{name}_{step_digest}_{index}"


def _legacy_step_hook_id(name: str, index: int) -> str:
    """Id format used before step hook ids were scoped to their step."""
    return f"step_hook_{name}_{index}"


def _legacy_hook_belongs_to_step(
    events: Iterable[Event], run_id: str, hook_id: str, step_id: str
) -> bool:
    """
    Report whether a legacy-format hook was created by step ``step_id``.

    Legacy ids do not name their step, and different steps could produce the
    same legacy id. The step that created a step hook always suspended on it,
    and that suspension is recorded with both ids (STEP_SUSPENDED, and
    WORKFLOW_SUSPENDED on inline paths). The hook belongs to the step only if
    every such record for the hook names this step: a hook no step suspended
    on, or one that several steps suspended on, is not attributed to any step.
    """
    run_prefix = f"{run_id}:"
    owners: set[str] = set()
    for event in events:
        if event.type not in (EventType.STEP_SUSPENDED, EventType.WORKFLOW_SUSPENDED):
            continue
        if event.data.get("hook_id") != hook_id:
            continue
        owner = event.data.get("step_id")
        if not owner:
            continue
        # Older workers recorded the composite "run_id:step_id" here.
        if owner.startswith(run_prefix):
            owner = owner[len(run_prefix) :]
        owners.add(owner)
    return owners == {step_id}


def _legacy_hooks_suspended_on(events: Iterable[Event], run_id: str, step_id: str) -> list[str]:
    """
    Return the legacy-format hooks step ``step_id`` suspended on, in call order.

    Older workers kept the step_hook() counter on the workflow context, so on
    inline paths (ONE_THREAD, force_local, local runtime) a step's legacy index
    could be offset by step_hook() calls of earlier steps. A step re-executes
    from the top and suspends on each of its calls in turn, so the order in
    which it first suspended on its hooks is the order of its calls: the n-th
    entry is the hook of its n-th call. Legacy hooks are the step hooks whose
    HOOK_CREATED records no step. Hooks other steps also suspended on keep
    their position here; _legacy_hook_belongs_to_step() rejects them.
    """
    events = list(events)
    legacy = {
        event.data.get("hook_id")
        for event in events
        if event.type == EventType.HOOK_CREATED
        and event.data.get("step_id") is None
        and str(event.data.get("hook_id", "")).startswith("step_hook_")
    }
    run_prefix = f"{run_id}:"
    order: list[str] = []
    for event in events:
        if event.type not in (EventType.STEP_SUSPENDED, EventType.WORKFLOW_SUSPENDED):
            continue
        hook_id = event.data.get("hook_id")
        if not isinstance(hook_id, str) or hook_id not in legacy or hook_id in order:
            continue
        owner = event.data.get("step_id") or ""
        if owner.startswith(run_prefix):
            owner = owner[len(run_prefix) :]
        if owner == step_id:
            order.append(hook_id)
    return order


def _find_hook_events(
    events: Iterable[Event], hook_id: str, owner_step_id: str | None
) -> tuple[Event | None, Event | None]:
    """
    Return the (HOOK_RECEIVED, HOOK_CREATED) events recorded for ``hook_id``.

    Only a HOOK_CREATED whose recorded ``step_id`` equals ``owner_step_id``
    counts: step-scoped hooks always record the step that created them, and
    legacy hooks (``owner_step_id=None``) never record one. ``events`` is in log
    order, and an answer counts only if it was recorded after that HOOK_CREATED,
    as resume_hook() guarantees; anything else under the same id is ignored.
    """
    hook_received = None
    hook_created = None
    for event in events:
        if event.data.get("hook_id") != hook_id:
            continue
        if event.type == EventType.HOOK_CREATED:
            if event.data.get("step_id") == owner_step_id:
                hook_created = event
        elif event.type == EventType.HOOK_RECEIVED and hook_created is not None:
            hook_received = event
    return hook_received, hook_created


async def step_hook(
    name: str,
    *,
    timeout: str | int | None = None,
    on_created: Callable[[str], Awaitable[None]] | None = None,
    payload_schema: type[BaseModel] | None = None,
    on_timeout: Literal["suspend", "return"] = "suspend",
) -> Any:
    """
    Wait for an external event from within a @step function.

    Creates a hook and suspends the step. When resume_hook() is called
    with the token, the step is re-executed and step_hook() returns
    the payload from the hook.

    The step function MUST be idempotent: it will re-execute from the
    beginning on resume. Use save_step_checkpoint() / load_step_checkpoint()
    to persist state across suspensions.

    Args:
        name: Human-readable name for the hook
        timeout: Optional max wait time (str duration or seconds)
        on_created: Optional async callback with the hook token
        payload_schema: Optional Pydantic model for payload validation
        on_timeout: What to do when ``timeout`` elapses without a resume.
            "suspend" (default): keep waiting for resume_hook() — legacy behavior.
            "return": the runtime schedules a resume at the deadline and this
            call returns the ``STEP_HOOK_TIMEOUT`` sentinel on re-execution.

    Returns:
        Payload from resume_hook(), or ``STEP_HOOK_TIMEOUT`` when the hook
        expired and ``on_timeout="return"``

    Raises:
        RuntimeError: If called outside a step context

    Example:
        @step
        async def review_step():
            await save_step_checkpoint({"draft": "..."})

            async def notify(token):
                await send_to_reviewer(token)

            feedback = await step_hook("review", on_created=notify)
            return feedback
    """
    if not has_context():
        raise RuntimeError(
            "step_hook() must be called within a @step function running in a workflow context."
        )

    ctx = get_context()
    storage = ctx._storage if hasattr(ctx, "_storage") else None

    if storage is None:
        raise RuntimeError("step_hook() requires durable mode with a storage backend.")

    # Get step execution context
    step_run_id = get_step_run_id()
    if step_run_id is None:
        raise RuntimeError(
            "step_hook() must be called within a @step function. "
            "Use hook() for workflow-level hooks."
        )

    # Identify the step in the event log. The engine records a STEP_SUSPENDED
    # event from the SuspensionSignal below (so replay does not treat the step
    # as still in progress), and that event must carry the *deterministic*
    # step id — not the composite "run_id:step_id" checkpoint key. Prefer the
    # id/name plumbed through the step execution context; fall back to stripping
    # the run_id prefix off step_run_id for callers that did not provide them.
    signal_step_id = get_step_id()
    if signal_step_id is None:
        prefix = f"{ctx.run_id}:"
        signal_step_id = (
            step_run_id[len(prefix) :] if step_run_id.startswith(prefix) else step_run_id
        )
    signal_step_name = get_step_name()

    # The hook id names the step and the index of this call within the step
    # execution. Every step execution starts its own counter at 0 (see
    # set_step_execution_context), so re-executions and retries of a step
    # reproduce its ids, and no step can see another step's hook.
    counter = get_step_hook_counter_cell()
    if counter is None:
        raise RuntimeError("step_hook() must be called within a @step function.")
    hook_index = counter.value
    counter.value = hook_index + 1
    hook_id = step_hook_id(signal_step_id, name, hook_index)

    # Check if hook result is already available (from previous execution)
    events = await storage.get_events(ctx.run_id)
    hook_received, hook_created_event = _find_hook_events(events, hook_id, signal_step_id)

    if hook_created_event is None:
        # A step suspended by an older worker waits on a hook with a legacy id.
        # Keep using that hook, but only if it provably belongs to this step.
        # If the app restored the counter, it reproduces the legacy index
        # itself. Otherwise the legacy index may be offset, so take the hook
        # this step suspended on for this call (see _legacy_hooks_suspended_on).
        legacy_id: str | None
        if counter.restored:
            legacy_id = _legacy_step_hook_id(name, hook_index)
        else:
            suspended_on = _legacy_hooks_suspended_on(events, ctx.run_id, signal_step_id)
            legacy_id = suspended_on[hook_index] if hook_index < len(suspended_on) else None
        if legacy_id is not None:
            legacy_received, legacy_created = _find_hook_events(events, legacy_id, None)
            if (
                legacy_created is not None
                and legacy_created.data.get("name") == name
                and _legacy_hook_belongs_to_step(events, ctx.run_id, legacy_id, signal_step_id)
            ):
                hook_id = legacy_id
                hook_received, hook_created_event = legacy_received, legacy_created

    # If hook was already received, return the payload (replay)
    if hook_received is not None:
        from pyworkflow.serialization.decoder import deserialize

        payload = deserialize(cast(str, hook_received.data.get("payload")))
        logger.debug(
            f"Step hook '{name}' already received, returning cached payload",
            run_id=ctx.run_id,
            hook_id=hook_id,
        )
        return payload

    # If hook was already created but not received, check expiry, else re-suspend
    if hook_created_event is not None:
        expires_at: datetime | None = None
        expires_at_raw = hook_created_event.data.get("expires_at")
        if expires_at_raw:
            expires_at = datetime.fromisoformat(expires_at_raw)

        if on_timeout == "return" and expires_at is not None and datetime.now(UTC) >= expires_at:
            from pyworkflow.engine.events import create_hook_expired_event
            from pyworkflow.storage.schemas import HookStatus

            await storage.record_event(
                create_hook_expired_event(run_id=ctx.run_id, hook_id=hook_id)
            )
            try:
                await storage.update_hook_status(hook_id, HookStatus.EXPIRED, run_id=ctx.run_id)
            except Exception:
                # Best-effort: the HOOK_EXPIRED event is authoritative for replay;
                # a failed status update must not fail the step.
                logger.warning(
                    f"Step hook '{name}' expired but status update failed",
                    run_id=ctx.run_id,
                    hook_id=hook_id,
                )
            logger.info(
                f"Step hook '{name}' expired, returning timeout sentinel",
                run_id=ctx.run_id,
                hook_id=hook_id,
            )
            return STEP_HOOK_TIMEOUT

        logger.debug(
            f"Step hook '{name}' already created, re-suspending",
            run_id=ctx.run_id,
            hook_id=hook_id,
        )
        # Re-arm the deadline resume only for on_timeout="return" with a future
        # deadline: the runtime schedules a resume at resume_at, and scheduling
        # one in the past would busy-loop resume → re-suspend.
        resume_data: dict[str, Any] = {}
        if on_timeout == "return" and expires_at is not None and datetime.now(UTC) < expires_at:
            resume_data["resume_at"] = expires_at
        raise SuspensionSignal(
            reason=f"step_hook:{hook_id}",
            hook_id=hook_id,
            step_id=signal_step_id,
            step_name=signal_step_name,
            **resume_data,
        )

    # Parse timeout
    timeout_seconds: int | None = None
    if timeout is not None:
        if isinstance(timeout, str):
            from pyworkflow.utils.duration import parse_duration

            timeout_seconds = parse_duration(timeout)
        else:
            timeout_seconds = int(timeout)

    # Mint the hook token. Only its digest is persisted; the token itself goes
    # to on_created and nowhere else.
    from pyworkflow.primitives.resume_hook import issue_hook_token

    token, token_hash = issue_hook_token(ctx.run_id, hook_id)

    # Record HOOK_CREATED event
    from pyworkflow.engine.events import create_hook_created_event

    hook_event = create_hook_created_event(
        run_id=ctx.run_id,
        hook_id=hook_id,
        token_hash=token_hash,
        timeout_seconds=timeout_seconds,
        name=name,
    )
    # Record which step owns the hook: lookups only accept a HOOK_CREATED
    # recorded by the same step (see _find_hook_events).
    hook_event.data["step_id"] = signal_step_id
    await storage.record_event(hook_event)

    # Create hook record in storage
    from pyworkflow.storage.schemas import Hook, HookStatus

    hook_record = Hook(
        hook_id=hook_id,
        run_id=ctx.run_id,
        name=name,
        token=token_hash,
        status=HookStatus.PENDING,
        payload_schema=payload_schema.__name__ if payload_schema else None,
    )
    if timeout_seconds:
        hook_record.expires_at = datetime.now(UTC) + timedelta(seconds=timeout_seconds)

    await storage.create_hook(hook_record)

    logger.info(
        f"Step hook created: '{name}'",
        run_id=ctx.run_id,
        hook_id=hook_id,
        step_run_id=step_run_id,
    )

    # Call on_created callback if provided
    if on_created:
        from pyworkflow.primitives.resume_hook import invoke_on_created

        await invoke_on_created(on_created, token, hook_id)

    # Raise SuspensionSignal to suspend the step. For on_timeout="return",
    # carry the deadline so the runtime schedules a resume at expiry — without
    # it, an expired hook nobody resumes would suspend the workflow forever.
    suspend_data: dict[str, Any] = {}
    if on_timeout == "return" and hook_record.expires_at is not None:
        suspend_data["resume_at"] = hook_record.expires_at
    raise SuspensionSignal(
        reason=f"step_hook:{hook_id}",
        hook_id=hook_id,
        step_id=signal_step_id,
        step_name=signal_step_name,
        **suspend_data,
    )

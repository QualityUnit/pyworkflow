"""
@step decorator for defining workflow steps.

Steps are isolated, retryable units of work that:
- Execute actual business logic
- Have automatic retry on failure
- Cache results for replay
- Run independently (can be distributed)

Supports multiple runtimes:
- Local: In-process execution with optional event sourcing
- Celery: Distributed execution via Celery workers
- AWS: AWS Durable Lambda Functions with automatic checkpointing
"""

import functools
import hashlib
import inspect
from collections.abc import Callable
from typing import Any

from loguru import logger

from pyworkflow.context import get_context, has_context
from pyworkflow.core.exceptions import FatalError, RetryableError, SuspensionSignal
from pyworkflow.core.registry import register_step
from pyworkflow.core.strategy import WorkflowRunStrategy
from pyworkflow.core.validation import validate_step_parameters
from pyworkflow.engine.events import (
    create_step_completed_event,
    create_step_failed_event,
    create_step_started_event,
)
from pyworkflow.primitives.step_checkpoint import (
    reset_step_execution_context,
    set_step_execution_context,
)
from pyworkflow.serialization.encoder import serialize, serialize_args, serialize_kwargs


def _get_aws_context() -> Any | None:
    """
    Get the current AWS workflow context if running in AWS environment.

    Returns None if not in AWS context or AWS module not available.
    """
    try:
        from pyworkflow.aws.context import get_aws_context

        return get_aws_context()
    except ImportError:
        # AWS module not installed
        return None


def step(
    name: str | None = None,
    max_retries: int = 3,
    retry_delay: str | int | list[int] = "exponential",
    timeout: int | None = None,
    metadata: dict[str, Any] | None = None,
    force_local: bool = False,
    is_generator: bool = False,
) -> Callable:
    """
    Decorator to mark functions as workflow steps.

    Steps are isolated units of work with automatic retry and result caching.
    They can be called both within workflows and independently.

    Args:
        name: Optional step name (defaults to function name)
        max_retries: Maximum number of retry attempts (default: 3)
        retry_delay: Retry delay strategy:
            - "exponential": Exponential backoff (1s, 2s, 4s, 8s, ...)
            - int: Fixed delay in seconds
            - List[int]: Custom delays for each retry
        timeout: Optional timeout in seconds
        metadata: Optional metadata dictionary
        force_local: If True, always execute inline even in distributed
            runtimes (e.g., Celery). Useful for lightweight steps where
            the overhead of message broker dispatch is undesirable.
        is_generator: If True, creates a Langfuse generation span instead of
            a regular span. Use for LLM/AI steps that produce generated content.

    Returns:
        Decorated step function

    Examples:
        @step
        async def simple_step(x: int):
            return x * 2

        @step(max_retries=5, retry_delay=10)
        async def api_call(url: str):
            response = await httpx.get(url)
            return response.json()

        @step(retry_delay=[5, 30, 300])
        async def custom_retry_step():
            # Retries: after 5s, then 30s, then 300s
            pass

        @step(force_local=True)
        async def quick_transform(data: dict):
            # Executes inline even when runtime is Celery
            return {k: v.upper() for k, v in data.items()}

    Stable step ids:
        A step's id (its replay and result-cache key) is derived from its
        arguments. A caller can set it instead with the reserved keyword
        ``_pyworkflow_step_id`` (or ``step_id``, unless the step declares a
        parameter of that name, which then receives the value like any other
        argument). Don't call a step with ``**untrusted_dict``: the dict
        could set the step id.

            await fetch_daily_rates(today(), _pyworkflow_step_id="rates")
    """

    def decorator(func: Callable) -> Callable:
        step_name = name or func.__name__
        # A step with its own 'step_id' parameter receives that argument; only
        # the un-collidable reserved kwarg overrides its step id.
        declares_step_id = _declares_keyword_parameter(func, "step_id")

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            # Extract the reserved step id override if provided (for stable caching).
            # This allows callers to specify a stable step_id when arguments contain
            # dynamic values (e.g., timestamps) that would otherwise break replay.
            step_id_override = kwargs.pop(STEP_ID_OVERRIDE_KWARG, None)
            if not declares_step_id:
                legacy_override = kwargs.pop("step_id", None)
                if step_id_override is None:
                    step_id_override = legacy_override

            # Check if running in AWS Durable Lambda context
            aws_ctx = _get_aws_context()
            if aws_ctx is not None:
                logger.debug(f"Step {step_name} running in AWS context, delegating to AWS SDK")
                # Delegate to AWS context for checkpointed execution
                return aws_ctx.execute_step(func, *args, step_name=step_name, **kwargs)

            # Check if we're in a workflow context
            if not has_context():
                # Called outside workflow - execute directly
                logger.debug(f"Step {step_name} called outside workflow, executing directly")
                return await func(*args, **kwargs)

            ctx = get_context()

            # Check for cancellation before executing step
            await ctx.check_cancellation()

            # Transient mode: execute directly without event sourcing
            # Retries are still supported via direct execution
            if not ctx.is_durable:
                logger.debug(
                    f"Step {step_name} in transient mode, executing directly",
                    run_id=ctx.run_id,
                )
                # Validate parameters before execution
                validate_step_parameters(func, args, kwargs, step_name)
                return await _execute_with_retries(
                    func, args, kwargs, step_name, max_retries, retry_delay
                )

            # Durable mode: use event sourcing
            # Use provided step_id or generate from name + args
            step_id = _get_or_generate_step_id(step_name, args, kwargs, step_id_override)

            # Check if step has already failed (must check BEFORE cached result check)
            # A failed step has no cached result, so should_execute_step would return True
            # and skip this check if it were inside the should_execute_step block
            if ctx.has_step_failed(step_id):
                error_info = ctx.get_step_failure(step_id)
                logger.error(
                    f"Step {step_name} failed on remote worker",
                    run_id=ctx.run_id,
                    step_id=step_id,
                    error=error_info.get("error") if error_info else "Unknown error",
                )
                raise FatalError(
                    f"Step {step_name} failed: "
                    f"{error_info.get('error') if error_info else 'Unknown error'}"
                )

            # Check if step has already completed (replay)
            if not ctx.should_execute_step(step_id):
                logger.debug(
                    f"Step {step_name} already completed, using cached result",
                    run_id=ctx.run_id,
                    step_id=step_id,
                )
                return ctx.get_step_result(step_id)

            # Check if step is already in progress (dispatched to Celery but not completed)
            # This prevents re-dispatch during resume when step is still running/retrying
            if ctx.is_step_in_progress(step_id):
                logger.debug(
                    f"Step {step_name} already in progress, waiting for completion",
                    run_id=ctx.run_id,
                    step_id=step_id,
                )
                # Re-suspend and wait for existing task to complete
                raise SuspensionSignal(
                    reason=f"step_dispatch:{step_id}",
                    step_id=step_id,
                    step_name=step_name,
                )

            # ========== Distributed Step Dispatch ==========
            # When running in a distributed runtime (e.g., Celery), dispatch steps
            # to step workers instead of executing inline.
            # Steps marked with force_local=True skip dispatch and execute inline,
            # while still recording proper events for durability.
            # Also check metadata dict for force_local (allows passing via
            # metadata={"force_local": True} when the dedicated parameter
            # is not yet available in the installed version).
            #
            # A run on the ONE_THREAD strategy skips dispatch for every step, so
            # force_local is redundant under it — the whole run is already
            # inline. force_local keeps its meaning as a per-step opt-out of the
            # DISTRIBUTED default.
            _is_force_local = force_local or (metadata or {}).get("force_local", False)
            _run_is_one_thread = ctx.workflow_run_strategy is WorkflowRunStrategy.ONE_THREAD
            if ctx.runtime == "celery" and not _is_force_local and not _run_is_one_thread:
                # Validate parameters before dispatching to Celery
                validate_step_parameters(func, args, kwargs, step_name)
                return await _dispatch_step_to_celery(
                    ctx=ctx,
                    func=func,
                    args=args,
                    kwargs=kwargs,
                    step_name=step_name,
                    step_id=step_id,
                    max_retries=max_retries,
                    retry_delay=retry_delay,
                    timeout=timeout,
                    is_generator=is_generator,
                )

            # Check if we're resuming from a retry
            retry_state = ctx.get_retry_state(step_id)
            if retry_state:
                current_attempt = retry_state["current_attempt"]
                resume_at = retry_state.get("resume_at")

                # Check if retry delay has elapsed during replay
                if ctx.is_replaying and resume_at:
                    from datetime import UTC, datetime

                    now = datetime.now(UTC)
                    if now < resume_at:
                        # Not ready to retry yet - re-raise suspension
                        logger.debug(
                            f"Retry delay not elapsed for {step_name}, re-suspending",
                            run_id=ctx.run_id,
                            step_id=step_id,
                            current_attempt=current_attempt,
                            resume_at=resume_at.isoformat(),
                        )
                        raise SuspensionSignal(
                            reason=f"retry:{step_id}",
                            resume_at=resume_at,
                            step_id=step_id,
                            attempt=current_attempt,
                        )
            else:
                current_attempt = 1

            # A ONE_THREAD run skips STEP_STARTED: nothing dispatches, so the
            # in-progress tracking it feeds has no reader, and replay ignores it.
            # STEP_COMPLETED is NOT skipped — replay.py restores step results
            # from it, and a ONE_THREAD run still suspends on hooks and sleeps,
            # where dropping it would re-execute every step already done in an
            # earlier pass (re-emitting its side effects and re-charging its
            # cost). validate_event_limits() goes with STEP_STARTED because it
            # loads the whole journal just to count it, which is the cost this
            # strategy exists to avoid; count_inline_step() keeps the runaway
            # guard from memory instead.
            if not _run_is_one_thread:
                # Validate event limits before executing step
                await ctx.validate_event_limits()

                # Record step start event
                start_event = create_step_started_event(
                    run_id=ctx.run_id,
                    step_id=step_id,
                    step_name=step_name,
                    args=serialize_args(*args),
                    kwargs=serialize_kwargs(**kwargs),
                    attempt=current_attempt,
                )
                await ctx.storage.record_event(start_event)  # type: ignore[union-attr]
            else:
                # No STEP_STARTED means no journal to count, so the runaway guard
                # counts the steps this pass has run, in memory.
                ctx.count_inline_step()

            logger.info(
                f"Executing step: {step_name} (attempt {current_attempt}/{max_retries + 1})",
                run_id=ctx.run_id,
                step_id=step_id,
                step_name=step_name,
                attempt=current_attempt,
            )

            # Check for cancellation before executing step
            await ctx.check_cancellation()

            # Validate parameters before execution
            validate_step_parameters(func, args, kwargs, step_name)

            # Set up step execution context for checkpoint/hook primitives
            step_exec_key = f"{ctx.run_id}:{step_id}"
            step_exec_tokens = set_step_execution_context(
                step_exec_key, ctx.storage, step_id=step_id, step_name=step_name
            )

            try:
                # Execute step function
                result = await func(*args, **kwargs)

                # Record completion event. Recorded under every strategy: this
                # is what replay reads to skip a step that already ran.
                completion_event = create_step_completed_event(
                    run_id=ctx.run_id,
                    step_id=step_id,
                    result=serialize(result),
                    step_name=step_name,
                )
                await ctx.storage.record_event(completion_event)  # type: ignore[union-attr]

                # Cache result for replay
                ctx.cache_step_result(step_id, result)

                # Clear retry state on success
                ctx.clear_retry_state(step_id)

                logger.info(
                    f"Step completed: {step_name}",
                    run_id=ctx.run_id,
                    step_id=step_id,
                )

                # Record tracing span for locally executed step
                _record_step_tracing(ctx, step_name, step_id, is_generator, result, args, kwargs)

                return result

            except SuspensionSignal:
                # step_hook() raised SuspensionSignal — propagate to suspend workflow
                logger.info(
                    f"Step suspended via step_hook: {step_name}",
                    run_id=ctx.run_id,
                    step_id=step_id,
                )
                raise

            except FatalError as e:
                # Fatal error - don't retry
                logger.error(
                    f"Step failed (fatal): {step_name}",
                    run_id=ctx.run_id,
                    step_id=step_id,
                    error=str(e),
                )

                # Record failure event
                failure_event = create_step_failed_event(
                    run_id=ctx.run_id,
                    step_id=step_id,
                    error=str(e),
                    error_type=type(e).__name__,
                    is_retryable=False,
                    attempt=current_attempt,
                )
                await ctx.storage.record_event(failure_event)  # type: ignore[union-attr]

                # Clear retry state
                ctx.clear_retry_state(step_id)

                raise

            except (RetryableError, Exception) as e:
                # Handle retriable errors (RetryableError or generic Exception)
                # FatalError is already handled above
                is_retryable_error = isinstance(e, RetryableError)

                # Check if we have retries left
                if current_attempt <= max_retries:
                    # We can retry
                    next_attempt = current_attempt + 1

                    # Calculate retry delay
                    delay_seconds: float
                    if isinstance(e, RetryableError) and e.retry_after is not None:
                        # Use RetryableError's specified delay
                        delay_seconds = float(e.get_retry_delay_seconds() or 0)
                    else:
                        # Use step's configured retry delay strategy
                        delay_seconds = _get_retry_delay(retry_delay, current_attempt - 1)

                    # Calculate resume time
                    from datetime import UTC, datetime, timedelta

                    resume_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)

                    logger.warning(
                        f"Step failed (retriable): {step_name}, "
                        f"retrying in {delay_seconds}s (attempt {next_attempt}/{max_retries + 1})",
                        run_id=ctx.run_id,
                        step_id=step_id,
                        error=str(e),
                        current_attempt=current_attempt,
                        next_attempt=next_attempt,
                    )

                    # Record STEP_FAILED event
                    failure_event = create_step_failed_event(
                        run_id=ctx.run_id,
                        step_id=step_id,
                        error=str(e),
                        error_type=type(e).__name__,
                        is_retryable=True,
                        attempt=current_attempt,
                    )
                    await ctx.storage.record_event(failure_event)  # type: ignore[union-attr]

                    # Record STEP_RETRYING event
                    from pyworkflow.engine.events import create_step_retrying_event

                    retrying_event = create_step_retrying_event(
                        run_id=ctx.run_id,
                        step_id=step_id,
                        attempt=next_attempt,
                        retry_after=str(int(delay_seconds)),
                        error=str(e),
                    )
                    # Add additional fields to event data
                    retrying_event.data["resume_at"] = resume_at.isoformat()
                    retrying_event.data["retry_strategy"] = str(retry_delay)
                    retrying_event.data["max_retries"] = max_retries
                    await ctx.storage.record_event(retrying_event)  # type: ignore[union-attr]

                    # Update retry state in context
                    ctx.set_retry_state(
                        step_id=step_id,
                        attempt=next_attempt,
                        resume_at=resume_at,
                        max_retries=max_retries,
                        retry_delay=retry_delay,
                        last_error=str(e),
                    )

                    # Raise suspension signal to pause workflow
                    # Note: The workflow-level exception handler will schedule automatic resumption
                    raise SuspensionSignal(
                        reason=f"retry:{step_id}",
                        resume_at=resume_at,
                        step_id=step_id,
                        attempt=next_attempt,
                    )

                else:
                    # Max retries exhausted
                    logger.error(
                        f"Step failed after {max_retries + 1} attempts: {step_name}",
                        run_id=ctx.run_id,
                        step_id=step_id,
                        error=str(e),
                        total_attempts=current_attempt,
                    )

                    # Record final STEP_FAILED event
                    # is_retryable=False since we've exhausted all retries
                    failure_event = create_step_failed_event(
                        run_id=ctx.run_id,
                        step_id=step_id,
                        error=str(e),
                        error_type=type(e).__name__,
                        is_retryable=False,
                        attempt=current_attempt,
                    )
                    await ctx.storage.record_event(failure_event)  # type: ignore[union-attr]

                    ctx.clear_retry_state(step_id)

                    # Convert to RetryableError if it wasn't already
                    if not is_retryable_error:
                        raise RetryableError(
                            f"Step {step_name} failed after {max_retries + 1} attempts: {e}"
                        ) from e
                    else:
                        raise

            finally:
                reset_step_execution_context(step_exec_tokens)

        # Register step
        register_step(
            name=step_name,
            func=wrapper,
            original_func=func,
            max_retries=max_retries,
            retry_delay=str(retry_delay),
            timeout=timeout,
            metadata=metadata,
            force_local=force_local,
            is_generator=is_generator,
        )

        # Store metadata on wrapper
        wrapper.__step__ = True  # type: ignore[attr-defined]
        wrapper.__step_name__ = step_name  # type: ignore[attr-defined]
        wrapper.__step_max_retries__ = max_retries  # type: ignore[attr-defined]
        wrapper.__step_retry_delay__ = retry_delay  # type: ignore[attr-defined]
        wrapper.__step_timeout__ = timeout  # type: ignore[attr-defined]
        wrapper.__step_metadata__ = metadata or {}  # type: ignore[attr-defined]
        wrapper.__step_force_local__ = force_local  # type: ignore[attr-defined]
        wrapper.__step_is_generator__ = is_generator  # type: ignore[attr-defined]

        return wrapper

    return decorator


async def _execute_with_retries(
    func: Callable,
    args: tuple,
    kwargs: dict,
    step_name: str,
    max_retries: int,
    retry_delay: str | int | list[int],
) -> Any:
    """
    Execute a step function with retry logic (for transient mode).

    Args:
        func: The step function to execute
        args: Positional arguments
        kwargs: Keyword arguments
        step_name: Name of the step for logging
        max_retries: Maximum number of retry attempts
        retry_delay: Retry delay strategy

    Returns:
        Result of the function

    Raises:
        Exception: If all retries exhausted
    """
    import asyncio

    last_error: Exception | None = None

    for attempt in range(max_retries + 1):
        try:
            return await func(*args, **kwargs)

        except FatalError:
            # Fatal errors are not retried
            raise

        except Exception as e:
            last_error = e

            if attempt < max_retries:
                # Calculate delay
                delay = _get_retry_delay(retry_delay, attempt)

                logger.warning(
                    f"Step {step_name} failed (attempt {attempt + 1}/{max_retries + 1}), "
                    f"retrying in {delay}s",
                    error=str(e),
                )

                await asyncio.sleep(delay)
            else:
                # All retries exhausted
                logger.error(
                    f"Step {step_name} failed after {max_retries + 1} attempts",
                    error=str(e),
                )

    assert last_error is not None  # mypy: guaranteed by loop logic
    raise last_error


def _get_retry_delay(retry_delay: str | int | list[int], attempt: int) -> float:
    """
    Calculate retry delay based on strategy.

    Args:
        retry_delay: Delay strategy ("exponential", int, or list)
        attempt: Current attempt number (0-indexed)

    Returns:
        Delay in seconds
    """
    if retry_delay == "exponential":
        # Exponential backoff: 1, 2, 4, 8, 16, ... (capped at 300s)
        return min(2**attempt, 300)
    elif isinstance(retry_delay, int):
        return retry_delay
    elif isinstance(retry_delay, list):
        # Use custom delays, fall back to last value if out of range
        if attempt < len(retry_delay):
            return retry_delay[attempt]
        return retry_delay[-1] if retry_delay else 1
    else:
        # Default to 1 second
        return 1


#: Reserved keyword that sets a step's id when calling it (see ``step``).
STEP_ID_OVERRIDE_KWARG = "_pyworkflow_step_id"


def _declares_keyword_parameter(func: Callable, name: str) -> bool:
    """True if ``func`` has a parameter ``name`` that can be passed by keyword."""
    try:
        parameter = inspect.signature(func).parameters.get(name)
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _get_or_generate_step_id(
    step_name: str, args: tuple, kwargs: dict, step_id_override: str | None = None
) -> str:
    """
    Get step ID from override parameter or generate from arguments.

    If step_id_override is provided (via the reserved '_pyworkflow_step_id'
    kwarg, or 'step_id' for a step without a parameter of that name), use that
    for stable caching. Otherwise, fall back to deterministic argument-based
    generation.

    This is useful when step arguments contain dynamic values (e.g., timestamps,
    current date) that would otherwise cause the step_id to change on each
    execution, breaking event replay.

    Args:
        step_name: Step name
        args: Positional arguments
        kwargs: Keyword arguments
        step_id_override: Optional step ID override from the reserved kwarg

    Returns:
        Step ID (either from override or generated from arguments)
    """
    if step_id_override:
        return f"step_{step_name}_{step_id_override}"

    return _generate_step_id(step_name, args, kwargs)


def _generate_step_id(step_name: str, args: tuple, kwargs: dict) -> str:
    """
    Generate deterministic step ID based on name and arguments.

    This ensures the same step with same arguments always gets the same ID,
    enabling proper replay behavior.

    Args:
        step_name: Step name
        args: Positional arguments
        kwargs: Keyword arguments

    Returns:
        Deterministic step ID
    """
    # Serialize arguments
    args_str = serialize_args(*args)
    kwargs_str = serialize_kwargs(**kwargs)

    # Create hash of step name + arguments
    content = f"{step_name}:{args_str}:{kwargs_str}"
    hash_hex = hashlib.sha256(content.encode()).hexdigest()[:16]

    return f"step_{step_name}_{hash_hex}"


async def _dispatch_step_to_celery(
    ctx: Any,  # WorkflowContext
    func: Callable,
    args: tuple,
    kwargs: dict,
    step_name: str,
    step_id: str,
    max_retries: int,
    retry_delay: str | int | list[int],
    timeout: int | None,
    is_generator: bool = False,
) -> Any:
    """
    Dispatch step execution to Celery step worker.

    Instead of executing the step inline, this function:
    1. Records STEP_STARTED event
    2. Dispatches the step to execute_step_task on the steps queue
    3. Raises SuspensionSignal to pause the workflow

    The step worker will:
    1. Execute the step function
    2. Record STEP_COMPLETED/STEP_FAILED event
    3. Trigger workflow resumption

    Args:
        ctx: Workflow context
        func: Step function to execute
        args: Positional arguments
        kwargs: Keyword arguments
        step_name: Name of the step
        step_id: Deterministic step ID
        max_retries: Maximum retry attempts
        retry_delay: Retry delay strategy
        timeout: Optional timeout in seconds

    Returns:
        This function never returns normally - it always raises SuspensionSignal

    Raises:
        SuspensionSignal: To pause workflow while step executes on worker
    """
    from pyworkflow.celery.tasks import execute_step_task
    from pyworkflow.engine.events import EventType

    logger.info(
        f"Dispatching step to Celery worker: {step_name}",
        run_id=ctx.run_id,
        step_id=step_id,
    )

    # Defense-in-depth: check if STEP_STARTED was already recorded for this step.
    # This guards against duplicate dispatch when two resume tasks race and both
    # replay past the same step. If already started, re-suspend to wait for
    # the running task to complete via task_reject_on_worker_lost re-delivery.
    # Exception: if STEP_SUSPENDED was recorded (step_hook suspension), the step
    # needs re-dispatch so it can re-execute and find the HOOK_RECEIVED event.
    events = await ctx.storage.get_events(ctx.run_id)
    already_started = any(
        evt.type == EventType.STEP_STARTED and evt.data.get("step_id") == step_id for evt in events
    )
    was_suspended = any(
        evt.type == EventType.STEP_SUSPENDED and evt.data.get("step_id") == step_id
        for evt in events
    )
    if already_started and not was_suspended:
        logger.info(
            f"Step {step_name} already has STEP_STARTED event, re-suspending (task running)",
            run_id=ctx.run_id,
            step_id=step_id,
        )
        raise SuspensionSignal(
            reason=f"step_dispatch:{step_id}",
            step_id=step_id,
            step_name=step_name,
        )

    # Validate event limits before recording step event
    await ctx.validate_event_limits()

    # Record STEP_STARTED event
    start_event = create_step_started_event(
        run_id=ctx.run_id,
        step_id=step_id,
        step_name=step_name,
        args=serialize_args(*args),
        kwargs=serialize_kwargs(**kwargs),
        attempt=1,
    )
    await ctx.storage.record_event(start_event)

    # Serialize arguments for Celery transport
    args_json = serialize_args(*args)
    kwargs_json = serialize_kwargs(**kwargs)

    # Get step context data if available
    context_data = None
    context_class_name = None
    try:
        from pyworkflow.context.step_context import get_step_context, has_step_context

        if has_step_context():
            step_ctx = get_step_context()
            context_data = step_ctx.to_dict()
            context_class_name = f"{step_ctx.__class__.__module__}.{step_ctx.__class__.__name__}"
    except Exception:
        pass  # Step context not available

    # Dispatch to Celery step queue
    task_result = execute_step_task.delay(
        step_name=step_name,
        args_json=args_json,
        kwargs_json=kwargs_json,
        run_id=ctx.run_id,
        step_id=step_id,
        max_retries=max_retries,
        storage_config=ctx.storage_config,
        context_data=context_data,
        context_class_name=context_class_name,
        workflow_name=ctx.workflow_name,
        tracing=ctx.tracing,
        is_generator=is_generator,
    )

    logger.info(
        f"Step dispatched to Celery: {step_name}",
        run_id=ctx.run_id,
        step_id=step_id,
        task_id=task_result.id,
    )

    # Raise suspension signal - workflow will pause until step completes
    # The step worker will record STEP_COMPLETED and trigger resume
    raise SuspensionSignal(
        reason=f"step_dispatch:{step_id}",
        step_id=step_id,
        step_name=step_name,
        task_id=task_result.id,
    )


def _record_step_tracing(
    ctx: Any,
    step_name: str,
    step_id: str,
    is_generator: bool,
    result: Any,
    step_args: tuple = (),
    step_kwargs: dict | None = None,
) -> None:
    """Record a tracing span for a completed step. No-op if tracing is not configured."""
    tp = getattr(ctx, "_tracing_provider", None)
    if not tp:
        return
    try:
        trace_id = getattr(ctx, "_trace_id", None)
        if not trace_id:
            return

        step_input = dict(step_kwargs) if step_kwargs else {}
        if step_args:
            step_input["_args"] = [str(a)[:500] for a in step_args]

        tp.record_step_span(
            trace_id=trace_id,
            step_name=step_name,
            step_id=step_id,
            is_generator=is_generator,
            result=result,
            step_input=step_input or None,
            trace_name=ctx.workflow_name,
        )
    except Exception:
        pass  # Never fail the workflow because of tracing

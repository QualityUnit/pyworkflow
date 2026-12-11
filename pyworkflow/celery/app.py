"""
Celery application for distributed workflow execution.

This module configures Celery for:
- Distributed step execution across workers
- Automatic retry with exponential backoff
- Scheduled task execution (sleep resumption)
- Result persistence

Note: With Python 3.13, you may see "BufferError: Existing exports of data"
warnings in Celery logs. This is a known compatibility issue between Python 3.13's
garbage collector and Celery's saferepr module. It does not affect functionality.
"""

import math
import os
from datetime import timedelta
from typing import Any

from celery import Celery
from celery.signals import (
    worker_init,
    worker_process_init,
    worker_ready,
    worker_shutdown,
)
from kombu import Exchange, Queue

from pyworkflow.observability.logging import configure_logging

# Track if logging has been configured in this process
_logging_configured = False


def _configure_worker_logging() -> None:
    """Configure logging for the current worker process."""
    global _logging_configured
    if not _logging_configured:
        from loguru import logger as loguru_logger

        # Enable pyworkflow logging (may have been disabled by CLI)
        loguru_logger.enable("pyworkflow")

        log_level = os.getenv("PYWORKFLOW_LOG_LEVEL", "INFO").upper()
        configure_logging(level=log_level)
        _logging_configured = True


def _run_warmup_callable(dotted_path: str) -> None:
    """Import and call a warmup function from a dotted path like 'app.warmup.run_warmup'."""
    import importlib

    from loguru import logger as loguru_logger

    module_path, _, func_name = dotted_path.rpartition(".")
    if not module_path:
        loguru_logger.warning("PYWORKFLOW_WORKER_WARMUP: invalid path {!r}", dotted_path)
        return
    try:
        mod = importlib.import_module(module_path)
        func = getattr(mod, func_name)
        func()
        loguru_logger.info("PYWORKFLOW_WORKER_WARMUP: {} completed successfully", dotted_path)
    except Exception:
        loguru_logger.opt(exception=True).warning(
            "PYWORKFLOW_WORKER_WARMUP: failed to run {!r}", dotted_path
        )


def _run_startup_migrations() -> None:
    """Run pending DB migrations before the worker accepts tasks.

    Loads storage configuration from environment variables, creates a throwaway
    backend, calls ``connect()`` (which triggers ``_initialize_schema()`` →
    ``run_migrations()``), and disconnects. The pool is bound to a temporary
    event loop that lives only for this function, so the forked workers below
    start with no inherited state.

    Behavior:
    - If ``PYWORKFLOW_STORAGE_TYPE`` is unset, or points at a schema-less backend
      (``memory`` / ``file``), this is a no-op and tasks fall back to lazy init.
    - If migrations raise, the exception propagates — the worker fails to start
      rather than accepting tasks against a schema it can't read. That is the
      desired failure mode: a restart loop is louder than silent corruption.
    - Controllable via ``PYWORKFLOW_SKIP_STARTUP_MIGRATIONS=1`` for deployments
      that intentionally migrate out-of-band (e.g. a dedicated job).
    """
    import asyncio

    from loguru import logger as loguru_logger

    if os.getenv("PYWORKFLOW_SKIP_STARTUP_MIGRATIONS", "").lower() in ("1", "true", "yes"):
        loguru_logger.info("STARTUP_MIGRATIONS: skipped (PYWORKFLOW_SKIP_STARTUP_MIGRATIONS set)")
        return

    from pyworkflow.config import _load_env_storage_config

    config = _load_env_storage_config()
    if not config:
        loguru_logger.info(
            "STARTUP_MIGRATIONS: PYWORKFLOW_STORAGE_TYPE not set — skipping. "
            "Migrations will run lazily on first task that touches storage."
        )
        return

    storage_type = config.get("type")
    if storage_type in ("memory", "file"):
        loguru_logger.info(
            f"STARTUP_MIGRATIONS: skipping for type={storage_type} (schema-less backend)"
        )
        return

    loguru_logger.info(
        f"STARTUP_MIGRATIONS: connecting to {storage_type} to apply pending migrations"
    )

    async def _run() -> None:
        # Create the backend directly (bypassing the cache) so that the pool we
        # open here does not leak into the forked workers' storage cache. The
        # worker processes will each create their own pool on first task.
        from pyworkflow.storage.config import _create_storage_backend

        backend = _create_storage_backend(config)
        try:
            await backend.connect()
        finally:
            try:
                if hasattr(backend, "disconnect"):
                    await backend.disconnect()
            except Exception as e:
                loguru_logger.warning(f"STARTUP_MIGRATIONS: disconnect failed: {e}")

    try:
        asyncio.run(_run())
    except Exception:
        loguru_logger.opt(exception=True).error(
            "STARTUP_MIGRATIONS: FAILED — worker will not start"
        )
        raise

    # Declare that the schema is up-to-date in this process. Forked worker
    # children inherit the flag via copy-on-write, so every runtime connect()
    # in this pod will skip _initialize_schema() / run_migrations() entirely.
    from pyworkflow.storage.config import mark_schema_ensured

    mark_schema_ensured()

    loguru_logger.info(
        "STARTUP_MIGRATIONS: completed successfully — runtime connects will skip schema init"
    )


def is_sentinel_url(url: str) -> bool:
    """Check if URL uses sentinel:// or sentinel+ssl:// protocol."""
    return url.startswith("sentinel://") or url.startswith("sentinel+ssl://")


def parse_sentinel_url(url: str) -> tuple[list[tuple[str, int]], int, str | None]:
    """
    Parse a sentinel:// URL into sentinel hosts, database number, and password.

    Format: sentinel://[password@]host1:port1,host2:port2/db_number

    Args:
        url: Sentinel URL (sentinel:// or sentinel+ssl://)

    Returns:
        Tuple of ([(host, port), ...], db_number, password or None)

    Examples:
        >>> parse_sentinel_url("sentinel://host1:26379,host2:26379/0")
        ([('host1', 26379), ('host2', 26379)], 0, None)

        >>> parse_sentinel_url("sentinel://mypassword@host1:26379/0")
        ([('host1', 26379)], 0, 'mypassword')
    """
    # Remove protocol prefix
    if url.startswith("sentinel+ssl://"):
        url_without_protocol = url[len("sentinel+ssl://") :]
    elif url.startswith("sentinel://"):
        url_without_protocol = url[len("sentinel://") :]
    else:
        raise ValueError(f"Invalid sentinel URL: {url}")

    # Extract password if present (password@hosts)
    password: str | None = None
    if "@" in url_without_protocol:
        password, url_without_protocol = url_without_protocol.split("@", 1)

    # Extract database number from path
    db_number = 0
    if "/" in url_without_protocol:
        hosts_part, db_part = url_without_protocol.rsplit("/", 1)
        # Handle query params in db part
        if "?" in db_part:
            db_part = db_part.split("?")[0]
        if db_part:
            db_number = int(db_part)
    else:
        hosts_part = url_without_protocol
        # Handle query params
        if "?" in hosts_part:
            hosts_part = hosts_part.split("?")[0]

    # Parse hosts
    sentinels: list[tuple[str, int]] = []
    for host_port in hosts_part.split(","):
        host_port = host_port.strip()
        if not host_port:
            continue
        if ":" in host_port:
            host, port_str = host_port.rsplit(":", 1)
            sentinels.append((host, int(port_str)))
        else:
            # Default Sentinel port
            sentinels.append((host_port, 26379))

    return sentinels, db_number, password


def discover_workflows(modules: list[str] | None = None) -> None:
    """
    Discover and import workflow modules to register workflows with Celery workers.

    This function imports Python modules containing workflow definitions so that
    Celery workers can find and execute them.

    Args:
        modules: List of module paths to import (e.g., ["myapp.workflows", "myapp.tasks"])
                If None, reads from PYWORKFLOW_DISCOVER environment variable

    Environment Variables:
        PYWORKFLOW_DISCOVER: Comma-separated list of modules to import
                            Example: "myapp.workflows,myapp.tasks,examples.functional.basic_workflow"

    Examples:
        # Discover from environment variable
        discover_workflows()

        # Discover specific modules
        discover_workflows(["myapp.workflows", "myapp.tasks"])
    """
    if modules is None:
        # Read from environment variable
        discover_env = os.getenv("PYWORKFLOW_DISCOVER", "")
        if not discover_env:
            return
        modules = [m.strip() for m in discover_env.split(",") if m.strip()]

    for module_path in modules:
        try:
            __import__(module_path)
            print(f"✓ Discovered workflows from: {module_path}")
        except ImportError as e:
            print(f"✗ Failed to import {module_path}: {e}")


def _check_visibility_timeout(visibility_timeout: Any) -> float | None:
    """
    Validate the broker ``visibility_timeout`` against the execution lease (#821).

    Redis redelivers a message unacknowledged for longer than the timeout. A
    redelivered copy of a running task waits up to one lease TTL for the holder
    before re-checking, so a timeout below a few lease TTLs makes copies of
    every long task pile up. Countdowns are split to fit any timeout.

    Returns the timeout in seconds (a numeric string is converted, since the
    transport does arithmetic with it), or None when it is not set.
    """
    if visibility_timeout is None:
        return None
    try:
        if isinstance(visibility_timeout, bool):
            raise TypeError
        vt = float(visibility_timeout)
    except (TypeError, ValueError):
        raise ValueError(
            f"broker visibility_timeout must be a number of seconds, got {visibility_timeout!r}"
        ) from None
    if not math.isfinite(vt) or vt <= 0:
        raise ValueError(f"broker visibility_timeout must be a positive number, got {vt}")

    from pyworkflow.celery.lease import lease_ttl

    if vt < 4 * lease_ttl():
        from loguru import logger

        logger.warning(
            "Broker visibility_timeout is short compared to the execution lease TTL; "
            "tasks running longer than it are redelivered repeatedly while they run. "
            "Keep it well above the longest step (default 3600 s).",
            visibility_timeout=vt,
            lease_ttl=lease_ttl(),
        )
    return vt


def create_celery_app(
    broker_url: str | None = None,
    result_backend: str | None = None,
    app_name: str = "pyworkflow",
    sentinel_master_name: str | None = None,
    broker_transport_options: dict[str, Any] | None = None,
    result_backend_transport_options: dict[str, Any] | None = None,
    worker_max_memory_per_child: int | None = None,
    worker_max_tasks_per_child: int | None = None,
) -> Celery:
    """
    Create and configure a Celery application for PyWorkflow.

    Args:
        broker_url: Celery broker URL. Priority: parameter > PYWORKFLOW_CELERY_BROKER env var > redis://localhost:6379/0
        result_backend: Result backend URL. Priority: parameter > PYWORKFLOW_CELERY_RESULT_BACKEND env var > redis://localhost:6379/1
        app_name: Application name
        sentinel_master_name: Redis Sentinel master name. Priority: parameter > PYWORKFLOW_CELERY_SENTINEL_MASTER env var > "mymaster"
        broker_transport_options: Additional transport options for the broker (merged with defaults)
        result_backend_transport_options: Additional transport options for the result backend (merged with defaults)
        worker_max_memory_per_child: Max memory per worker child process (KB). Priority: parameter > PYWORKFLOW_WORKER_MAX_MEMORY env var > None (no limit)
        worker_max_tasks_per_child: Max tasks per worker child before recycling. Priority: parameter > PYWORKFLOW_WORKER_MAX_TASKS env var > None (no limit)

    Returns:
        Configured Celery application

    Environment Variables:
        PYWORKFLOW_CELERY_BROKER: Celery broker URL (used if broker_url param not provided)
        PYWORKFLOW_CELERY_RESULT_BACKEND: Result backend URL (used if result_backend param not provided)
        PYWORKFLOW_CELERY_SENTINEL_MASTER: Sentinel master name (used if sentinel_master_name param not provided)
        PYWORKFLOW_WORKER_MAX_MEMORY: Max memory per worker child (KB) (used if worker_max_memory_per_child param not provided)
        PYWORKFLOW_WORKER_MAX_TASKS: Max tasks per worker child (used if worker_max_tasks_per_child param not provided)
        PYWORKFLOW_RESCHEDULE_ON_SIGTERM: Hand in-flight tasks off to another worker when a worker is shut down
            (SIGTERM / spot reclaim), instead of waiting out the broker visibility_timeout. Default on; set to
            "0"/"false"/"no" to disable. See pyworkflow/celery/reschedule.py.
        PYWORKFLOW_SOFT_SHUTDOWN_TIMEOUT: Seconds a SIGTERMed worker lets running tasks finish before handing
            them off (default 20). Must be lower than the orchestrator's grace period.
        PYWORKFLOW_CANCEL_TASKS_ON_CONNECTION_LOSS: Terminate running tasks when the broker connection is lost,
            since their messages are redelivered (default on; "0" keeps them running at the risk of duplicates).
        PYWORKFLOW_LEASE_TTL: Seconds a run/step execution lease outlives its last heartbeat (default 30).
            A redelivered task whose worker died takes over after at most this long. See
            pyworkflow/celery/lease.py.
        PYWORKFLOW_MAX_COUNTDOWN: Longest countdown handed to the broker, in seconds (default: half the
            broker visibility_timeout; "0" disables). Longer sleeps, deadlines and retries are re-armed in
            hops so the broker never redelivers a waiting message.

    The broker ``visibility_timeout`` (``broker_transport_options``, default 3600 s) bounds how long a
    message may stay unacknowledged before Redis delivers it again. Countdowns are kept below it
    automatically; tasks that run longer than it are redelivered while still running, and the
    execution leases keep those copies from running the work a second time.

    Examples:
        # Default configuration (uses env vars if set, otherwise localhost Redis)
        app = create_celery_app()

        # Custom Redis
        app = create_celery_app(
            broker_url="redis://redis-host:6379/0",
            result_backend="redis://redis-host:6379/1"
        )

        # RabbitMQ with Redis backend
        app = create_celery_app(
            broker_url="amqp://guest:guest@rabbitmq:5672//",
            result_backend="redis://localhost:6379/1"
        )

        # Redis Sentinel for high availability
        app = create_celery_app(
            broker_url="sentinel://sentinel1:26379,sentinel2:26379,sentinel3:26379/0",
            result_backend="sentinel://sentinel1:26379,sentinel2:26379,sentinel3:26379/1",
            sentinel_master_name="mymaster"
        )
    """
    # Priority: parameter > environment variable > hardcoded default
    broker_url = broker_url or os.getenv("PYWORKFLOW_CELERY_BROKER") or "redis://localhost:6379/0"

    # Result backend defaults to None (disabled) unless explicitly set
    # Priority: parameter > non-empty environment variable > None (disabled)
    if result_backend is None:
        env_backend = os.getenv("PYWORKFLOW_CELERY_RESULT_BACKEND")
        # Only use env var if it's set AND non-empty
        if env_backend:
            result_backend = env_backend
        # Otherwise result_backend stays None (disabled)

    # Worker memory limits (KB) - prevents memory leaks from accumulating
    # Priority: parameter > env var > None (no limit by default)
    max_memory_env = os.getenv("PYWORKFLOW_WORKER_MAX_MEMORY")
    max_memory = worker_max_memory_per_child or (int(max_memory_env) if max_memory_env else None)

    max_tasks_env = os.getenv("PYWORKFLOW_WORKER_MAX_TASKS")
    max_tasks = worker_max_tasks_per_child or (int(max_tasks_env) if max_tasks_env else None)

    # Detect broker and backend types
    is_sentinel_broker = is_sentinel_url(broker_url)
    is_sentinel_backend = is_sentinel_url(result_backend) if result_backend else False
    is_redis_broker = broker_url.startswith("redis://") or broker_url.startswith("rediss://")

    # Get Sentinel master name from param, env, or default
    master_name = (
        sentinel_master_name or os.getenv("PYWORKFLOW_CELERY_SENTINEL_MASTER") or "mymaster"
    )

    # Build transport options for broker
    if is_sentinel_broker:
        sentinel_broker_opts: dict[str, Any] = {"master_name": master_name}
        # Merge with user options (user takes precedence)
        final_broker_opts: dict[str, Any] = {
            "visibility_timeout": 3600,
            **sentinel_broker_opts,
            **(broker_transport_options or {}),
        }
    else:
        final_broker_opts = {
            "visibility_timeout": 3600,
            **(broker_transport_options or {}),
        }

    vt = _check_visibility_timeout(final_broker_opts.get("visibility_timeout"))
    if isinstance(final_broker_opts.get("visibility_timeout"), str):
        final_broker_opts["visibility_timeout"] = vt

    # Build transport options for result backend
    if is_sentinel_backend:
        sentinel_backend_opts: dict[str, Any] = {"master_name": master_name}
        final_backend_opts: dict[str, Any] = {
            "visibility_timeout": 3600,
            **sentinel_backend_opts,
            **(result_backend_transport_options or {}),
        }
    else:
        final_backend_opts = {
            "visibility_timeout": 3600,
            **(result_backend_transport_options or {}),
        }

    # Create Celery app
    # When result_backend is None, explicitly use 'disabled' to prevent Celery
    # from trying to store results (which would fail if no backend is available)
    app = Celery(
        app_name,
        broker=broker_url,
        backend=result_backend if result_backend is not None else "disabled",
        include=[
            "pyworkflow.celery.tasks",
        ],
    )

    # Build configuration dict
    config_dict = {
        # Task execution settings
        "task_serializer": "json",
        "result_serializer": "json",
        "accept_content": ["json"],
        "timezone": "UTC",
        "enable_utc": True,
        # Broker transport options - prevent task redelivery
        # See: https://github.com/celery/celery/issues/5935
        "broker_transport_options": final_broker_opts,
        # Task routing — use direct exchange (each task specifies queue= explicitly)
        "task_default_queue": "pyworkflow.default",
        "task_default_exchange": "pyworkflow",
        "task_default_exchange_type": "direct",
        "task_default_routing_key": "pyworkflow.default",
        # Task queues
        "task_queues": (
            Queue("pyworkflow.default", Exchange("pyworkflow", type="direct")),
            Queue("pyworkflow.steps", Exchange("pyworkflow", type="direct")),
            Queue("pyworkflow.workflows", Exchange("pyworkflow", type="direct")),
            Queue("pyworkflow.schedules", Exchange("pyworkflow", type="direct")),
        ),
        # Task execution
        "task_acks_late": True,
        "task_reject_on_worker_lost": True,
        "worker_prefetch_multiplier": 1,  # Fair task distribution
        # Retry settings
        "task_autoretry_for": (),
        "task_retry_backoff": True,
        "task_retry_backoff_max": 600,  # 10 minutes max
        "task_retry_jitter": True,
        # Monitoring
        "worker_send_task_events": True,
        "task_send_sent_event": True,
        # Beat scheduler (for sleep resumption and periodic tasks)
        "beat_schedule": {
            "pyworkflow-data-retention": {
                "task": "pyworkflow.run_data_retention",
                "schedule": timedelta(hours=1),
                "options": {"queue": "pyworkflow.default"},
            },
            "pyworkflow-streams-drain-scheduled": {
                "task": "pyworkflow.streams.drain_scheduled_signals",
                "schedule": timedelta(seconds=30),
                "options": {"queue": "pyworkflow.default"},
            },
        },
        # Logging
        "worker_log_format": "[%(asctime)s: %(levelname)s/%(processName)s] %(message)s",
        "worker_task_log_format": "[%(asctime)s: %(levelname)s/%(processName)s] [%(task_name)s(%(task_id)s)] %(message)s",
        # Worker memory management - prevents memory leaks from accumulating
        # When set, workers are recycled after exceeding these limits
        "worker_max_memory_per_child": max_memory,  # KB, None = no limit
        "worker_max_tasks_per_child": max_tasks,  # None = no limit
    }

    # Only add result backend settings if enabled
    if result_backend is not None:
        config_dict.update(
            {
                "result_backend_transport_options": final_backend_opts,
                "result_expires": 3600,  # 1 hour
                "result_persistent": True,
            }
        )
    else:
        # Disable task result storage when no backend configured
        config_dict.update(
            {
                "task_ignore_result": True,  # Don't try to store task results
                "task_store_errors_even_if_ignored": False,  # Don't store errors either
            }
        )

    # SIGTERM handoff: let running tasks finish for a bounded time, then terminate
    # them and let the broker redeliver each one once. On a broker reconnect,
    # terminate running tasks whose messages are being redelivered. See reschedule.py.
    from pyworkflow.celery.reschedule import connection_loss_config, soft_shutdown_config

    config_dict.update(soft_shutdown_config())
    config_dict.update(connection_loss_config())

    # Configure Celery
    app.conf.update(config_dict)

    # Configure singleton locking for Redis or Sentinel brokers
    # This enables distributed locking to prevent duplicate task execution
    # Uses broker URL since result backend may be disabled
    if is_redis_broker or is_sentinel_broker:
        singleton_config = {
            "singleton_backend_url": broker_url,  # Use broker, not result backend
            "singleton_backend_is_sentinel": is_sentinel_broker,
            "singleton_sentinel_master": master_name if is_sentinel_broker else None,
            "singleton_key_prefix": "pyworkflow:lock:",
            "singleton_lock_expiry": 3600,  # 1 hour TTL (safety net)
        }
        app.conf.update(singleton_config)

    # Note: Logging is configured via Celery signals (worker_init, worker_process_init)
    # to ensure proper initialization AFTER process forking.
    # See on_worker_init() and on_worker_process_init() below.

    # Auto-discover workflows from environment variable or configured modules
    discover_workflows()

    return app


# Global Celery app instance
# Can be customized by calling create_celery_app() with custom config
celery_app = create_celery_app()


# ========== Celery Worker Signals ==========
# These signals ensure proper initialization in forked worker processes


@worker_init.connect
def on_worker_init(**kwargs):
    """
    Called when the main worker process starts (before forking).

    For prefork pool, this runs in the parent process.
    For solo/threads pool, this is the main initialization point.
    """
    _configure_worker_logging()

    # Run user-defined warmup in the main process BEFORE forking.
    # Modules loaded here are inherited by forked children via copy-on-write,
    # avoiding per-child memory allocation (and OOM kills).
    warmup_path = os.getenv("PYWORKFLOW_WORKER_WARMUP")
    if warmup_path:
        _run_warmup_callable(warmup_path)

    # Apply pending DB migrations once per pod, BEFORE any task is dispatched.
    # This replaces the old lazy "first task triggers connect() triggers
    # migrations" path, which was fragile: backend instances cached across
    # restarts (or inherited via fork) would skip migrations entirely because
    # _initialized was True without the migration check ever having run in
    # this process. Running at startup makes migration state observable in
    # the pod logs and fails the pod fast if the schema is incompatible.
    _run_startup_migrations()


@worker_process_init.connect
def on_worker_process_init(**kwargs):
    """
    Called when a worker child process is initialized (after forking).

    This is critical for prefork pool:
    - loguru's background thread doesn't survive fork()
    - We need a persistent event loop for connection pool reuse
    """
    _configure_worker_logging()

    # Initialize persistent event loop for this worker
    from pyworkflow.celery.loop import init_worker_loop

    init_worker_loop()


@worker_shutdown.connect
def on_worker_shutdown(**kwargs):
    """
    Called when the worker is shutting down.

    Cleans up:
    - Storage backend connections (PostgreSQL connection pools, etc.)
    - The persistent event loop
    """
    from loguru import logger

    from pyworkflow.celery.loop import close_worker_loop, run_async
    from pyworkflow.storage.config import disconnect_all_cached

    try:
        # Clean up storage connections using the persistent loop
        run_async(disconnect_all_cached())
    except Exception as e:
        # Log but don't fail shutdown
        logger.warning(f"Error during storage cleanup on shutdown: {e}")
    finally:
        # Close the persistent event loop
        close_worker_loop()


@worker_ready.connect
def on_worker_ready(sender=None, **_):
    """
    Make SIGTERM hand in-flight tasks off to another worker (soft + cold
    shutdown) instead of Celery's default warm shutdown. Installed here, after
    Celery has set up its own signal handlers. See pyworkflow/celery/reschedule.py.
    """
    from pyworkflow.celery.reschedule import install_sigterm_handoff

    install_sigterm_handoff(getattr(sender, "controller", None))


def get_celery_app() -> Celery:
    """
    Get the global Celery application instance.

    Returns:
        Celery application

    Example:
        from pyworkflow.celery.app import get_celery_app

        app = get_celery_app()
        app.conf.update(broker_url="redis://custom:6379/0")
    """
    return celery_app

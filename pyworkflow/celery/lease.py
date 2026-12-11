"""
Keep broker redeliveries from running pyworkflow work twice (#821).

Why this exists
---------------
With the Redis (and Sentinel) transport, a message that stays unacknowledged
longer than the broker ``visibility_timeout`` (an hour by default) is restored
to its queue and delivered again, flagged as redelivered. Two kinds of message
stay unacknowledged that long:

- ETA (countdown) messages: a worker holds them unacked in memory until they
  are due. A long durable sleep, hook deadline or step retry gets one extra copy
  per ``visibility_timeout``, and every copy fires at the same time.
- Long-running tasks: with ``task_acks_late`` a task is acked only when it
  finishes, so a step or workflow task running longer than the timeout is
  delivered again while it is still running.

A redelivered copy is indistinguishable from a delivery whose worker died, which
is the case the #734 recovery path handles. This module gives the tasks what
they need to tell the two apart, and to stop creating the copies in the first
place.

What it provides
----------------
Leases (liveness). A task that executes a workflow run or a step first takes a
lease on it in Redis and keeps it alive from a heartbeat thread while it runs.
Another delivery that finds the lease held knows the holder is alive. It waits
while the holder may be finishing or dying (up to one lease TTL), and only takes
over once the lease is released or has expired, so work for one run or step
never runs in two places at once. A worker that is killed stops renewing its
lease, which expires within the TTL, and recovery proceeds as before.

Message markers (dedup). Once a delivery has fully processed its message it
records ``(task_id, retries)`` as done. A copy of the same message that arrives
later, such as a restored ETA copy, sees the marker and is dropped instead of
running a second time.

Countdown hops. A countdown longer than half the ``visibility_timeout`` is never
handed to the broker in one piece. The message is published with a shorter
countdown and a ``pyworkflow_not_before`` header; when it fires early it
re-publishes itself until it is due. No message is then held unacked long enough
to be restored.

Leases and markers live in the Redis that the singleton locks already use (the
broker, unless ``singleton_backend_url`` points elsewhere). Without one, for
example with a RabbitMQ broker, which has no visibility timeout, every
operation here is a no-op and the tasks behave as before.

Settings:
- ``PYWORKFLOW_LEASE_TTL`` (seconds, default 30): how long a lease outlives its
  last heartbeat. A redelivered copy of a task whose worker died takes over
  after at most this long. The heartbeat runs every TTL/3.
- ``PYWORKFLOW_MAX_COUNTDOWN`` (seconds): the longest countdown handed to the
  broker. Defaults to half the ``visibility_timeout``; ``0`` disables hops.
"""

from __future__ import annotations

import math
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from celery import Task

    from pyworkflow.celery.singleton import RedisLockBackend

LEASE_KEY_PREFIX = "pyworkflow:lease:"
DONE_KEY_PREFIX = "pyworkflow:done:"

#: Message header: epoch seconds before which the task must not run.
NOT_BEFORE_HEADER = "pyworkflow_not_before"
#: Message header: this delivery re-checks a lease held by a live holder, and
#: takes over like a broker redelivery if the holder has died.
RECHECK_HEADER = "pyworkflow_recheck"

DEFAULT_LEASE_TTL = 30.0
MIN_LEASE_TTL = 3.0
#: Lower bound for how long a "message processed" marker is kept.
MIN_DONE_MARKER_TTL = 3600

# Renew / release only if the lease still holds our token.
_RENEW_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('pexpire', KEYS[1], ARGV[2]) else return 0 end"
)
_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)
# Mark a message processed only while still holding the lease (KEYS[1]).
_MARK_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "redis.call('set', KEYS[2], '1', 'EX', ARGV[2]) return 1 else return 0 end"
)


def lease_ttl() -> float:
    """Lease TTL in seconds (``PYWORKFLOW_LEASE_TTL``, default 30, at least 3)."""
    raw = os.getenv("PYWORKFLOW_LEASE_TTL", "").strip()
    try:
        ttl = float(raw) if raw else DEFAULT_LEASE_TTL
    except ValueError:
        ttl = math.nan
    if not math.isfinite(ttl):
        logger.warning("Invalid PYWORKFLOW_LEASE_TTL, using the default", value=raw)
        ttl = DEFAULT_LEASE_TTL
    return max(ttl, MIN_LEASE_TTL)


def max_countdown(*apps: Any) -> float | None:
    """
    The longest countdown that may be handed to the broker, in seconds.

    ``PYWORKFLOW_MAX_COUNTDOWN`` wins when set (``0`` disables the cap). Otherwise
    half the smallest ``visibility_timeout`` configured on the given apps and on
    the current app, so a message is always acked well before the broker would
    restore it. None when no visibility timeout is configured.
    """
    raw = os.getenv("PYWORKFLOW_MAX_COUNTDOWN", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
        if math.isfinite(value):
            return value if value > 0 else None
        logger.warning("Invalid PYWORKFLOW_MAX_COUNTDOWN, ignoring it", value=raw)

    vt = visibility_timeout(*apps)
    if vt is None:
        return None
    return max(1.0, vt / 2)


def visibility_timeout(*apps: Any) -> float | None:
    """The smallest broker ``visibility_timeout`` set on the given apps and the current app."""
    from celery import current_app

    timeouts: list[float] = []
    for app in (*apps, current_app):
        try:
            opts = app.conf.broker_transport_options or {}
            vt = float(opts.get("visibility_timeout") or 0)
        except Exception:
            continue
        if vt > 0 and math.isfinite(vt):
            timeouts.append(vt)
    return min(timeouts) if timeouts else None


def done_marker_ttl(*apps: Any) -> int:
    """
    How long a "message processed" marker is kept, in seconds.

    A copy of a message is restored at most one ``visibility_timeout`` after
    the delivery it copies started, so twice that (at least an hour) covers
    copies that also sit in a backlog for a while, without keeping a key per
    task in Redis for long.
    """
    vt = visibility_timeout(*apps)
    return max(MIN_DONE_MARKER_TTL, int(2 * vt)) if vt else 2 * MIN_DONE_MARKER_TTL


def cap_countdown(delay: float, *apps: Any) -> tuple[float, float | None]:
    """
    Split a countdown into what the broker may hold and the real due time.

    Returns ``(countdown, not_before)``. ``not_before`` is the epoch time the
    task is due when ``countdown`` had to be shortened, else None.
    """
    delay = max(0.0, delay)
    cap = max_countdown(*apps)
    if cap is None or delay <= cap:
        return delay, None
    return cap, time.time() + delay


def not_before(request: Any) -> float | None:
    """The ``pyworkflow_not_before`` header of the current delivery, if any."""
    value = _header(request, NOT_BEFORE_HEADER)
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def is_recheck(request: Any) -> bool:
    return bool(_header(request, RECHECK_HEADER))


def _header(request: Any, name: str) -> Any:
    # Custom message headers show up as attributes of the task request.
    value = getattr(request, name, None)
    if value is None:
        headers = getattr(request, "headers", None) or {}
        value = headers.get(name) if isinstance(headers, dict) else None
    return value


def forward_headers(request: Any, ours: dict[str, Any]) -> dict[str, Any]:
    """
    The headers for a re-published copy of the current delivery.

    Keeps the delivery's own headers, replaces pyworkflow's with ``ours`` and
    leaves out the ones whose value is None.
    """
    headers = {
        k: v
        for k, v in dict(getattr(request, "headers", None) or {}).items()
        if k not in (NOT_BEFORE_HEADER, RECHECK_HEADER)
    }
    headers.update({k: v for k, v in ours.items() if v is not None})
    return headers


def defer(task: Task, delay: float, *, recheck: bool = False) -> None:
    """
    Re-publish the current delivery to run again later.

    The caller then ends the delivery with ``celery.exceptions.Ignore``, so it
    is acked without storing a result. The copy keeps the task id, retry count,
    queue/routing and execution options (like ``Task.retry``), so it is the same
    message as far as the done markers are concerned. It bypasses the singleton
    lock (which the current delivery holds) and is capped like any other
    countdown.
    """
    from celery import Task as CeleryTask

    request = task.request
    countdown, later = cap_countdown(delay, task.app)
    nb = not_before(request)
    headers = forward_headers(
        request,
        {
            NOT_BEFORE_HEADER: nb if nb is not None else later,
            RECHECK_HEADER: True if recheck or is_recheck(request) else None,
        },
    )
    sig = task.signature_from_request(request, countdown=countdown, headers=headers)
    options = dict(sig.options)
    options.pop("redelivered", None)
    # Not part of the execution options Celery forwards on retry.
    if getattr(request, "ignore_result", False):
        options["ignore_result"] = True
    CeleryTask.apply_async(task, sig.args, sig.kwargs, **options)


class LeaseClient:
    """Lease and marker operations on the singleton-lock Redis."""

    def __init__(self, backend: RedisLockBackend) -> None:
        self._backend = backend

    @classmethod
    def for_task(cls, task: Any) -> LeaseClient | None:
        backend = getattr(task, "singleton_backend", None)
        return cls(backend) if backend is not None else None

    def _run(self, fn: Callable[[], Any]) -> Any:
        return self._backend._execute_with_refresh(fn)

    def try_acquire(self, key: str, token: str, ttl: float) -> bool:
        ms = int(ttl * 1000)
        return bool(self._run(lambda: self._backend.redis.set(key, token, nx=True, px=ms)))

    def renew(self, key: str, token: str, ttl: float) -> bool:
        ms = int(ttl * 1000)
        return bool(self._run(lambda: self._backend.redis.eval(_RENEW_SCRIPT, 1, key, token, ms)))

    def release(self, key: str, token: str) -> None:
        self._run(lambda: self._backend.redis.eval(_RELEASE_SCRIPT, 1, key, token))

    def holder(self, key: str) -> str | None:
        value = self._run(lambda: self._backend.redis.get(key))
        return str(value) if value is not None else None

    def mark(self, key: str, ttl: int) -> None:
        self._run(lambda: self._backend.redis.set(key, "1", ex=ttl))

    def mark_if_held(self, key: str, ttl: int, lease_key: str, token: str) -> bool:
        return bool(
            self._run(lambda: self._backend.redis.eval(_MARK_SCRIPT, 2, lease_key, key, token, ttl))
        )

    def is_marked(self, key: str) -> bool:
        return bool(self._run(lambda: self._backend.redis.exists(key)))


class Lease:
    """
    A lease on one run or step, renewed by a heartbeat thread while held.

    A lease without a client (no Redis) is always "acquired" and does nothing.
    """

    def __init__(self, client: LeaseClient | None, key: str, ttl: float | None = None) -> None:
        self.client = client
        self.key = key
        self.ttl = ttl if ttl is not None else lease_ttl()
        self.token = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        self.acquired = client is None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def try_acquire(self) -> bool:
        if self.client is None:
            return True
        try:
            self.acquired = self.client.try_acquire(self.key, self.token, self.ttl)
        except Exception as e:
            # Fail open: without Redis we cannot tell a live holder from a dead
            # one, so behave as before this guard existed.
            logger.warning(
                "Lease acquire failed, proceeding without a lease", key=self.key, error=str(e)
            )
            self.client = None
            self.acquired = True
        if self.acquired:
            self._start_heartbeat()
        return self.acquired

    def _start_heartbeat(self) -> None:
        if self.client is None or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._heartbeat, name=f"pyworkflow-lease-{self.key}", daemon=True
        )
        self._thread.start()

    def _heartbeat(self) -> None:
        assert self.client is not None
        interval = self.ttl / 3
        while not self._stop.wait(interval):
            try:
                if not self.client.renew(self.key, self.token, self.ttl):
                    logger.error(
                        "Lost the execution lease while still running; another delivery "
                        "may take over this work",
                        key=self.key,
                    )
                    return
            except Exception as e:
                logger.warning("Lease heartbeat failed", key=self.key, error=str(e))

    def release(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self.client is not None and self.acquired:
            try:
                self.client.release(self.key, self.token)
            except Exception as e:
                logger.warning("Lease release failed; it will expire", key=self.key, error=str(e))
        self.acquired = False


def run_lease_key(run_id: str) -> str:
    return f"{LEASE_KEY_PREFIX}run:{run_id}"


def step_lease_key(run_id: str, step_id: str) -> str:
    return f"{LEASE_KEY_PREFIX}step:{run_id}:{step_id}"


class DeliveryGuard:
    """
    What one task delivery needs to avoid duplicating work.

    - ``redelivered``: the broker redelivered this message, or it is a recheck of
      a lease that a live holder had. Only such a delivery may treat a RUNNING
      run as abandoned.
    - ``already_done()`` / ``mark_done()``: the done marker of this message.
    - ``acquire()``: take the lease on a run or step, waiting while
      ``keep_waiting()`` says the current holder may be finishing or dead.
    """

    def __init__(self, task: Any) -> None:
        self.task = task
        request = task.request
        self.client = LeaseClient.for_task(task)
        retries = getattr(request, "retries", 0) or 0
        self.message_key = f"{DONE_KEY_PREFIX}{request.id}:{retries}"
        delivery_info = getattr(request, "delivery_info", None) or {}
        self.redelivered = bool(delivery_info.get("redelivered")) or is_recheck(request)

    def already_done(self) -> bool:
        if self.client is None or not self.task.request.id:
            return False
        try:
            return self.client.is_marked(self.message_key)
        except Exception as e:
            logger.warning("Done-marker check failed", key=self.message_key, error=str(e))
            return False

    def mark_done(self, lease: Lease | None = None) -> None:
        """
        Record that this message was processed.

        With a held ``lease`` the marker is only written while the lease is
        still ours: a delivery that lost its lease (and may have been taken
        over) must not tell later copies that the work is done.
        """
        if self.client is None or not self.task.request.id:
            return
        ttl = done_marker_ttl(getattr(self.task, "app", None))
        try:
            if lease is not None and lease.client is not None:
                if not self.client.mark_if_held(self.message_key, ttl, lease.key, lease.token):
                    logger.warning(
                        "Lost the execution lease before finishing; not marking the "
                        "message processed",
                        key=self.message_key,
                    )
            else:
                self.client.mark(self.message_key, ttl)
        except Exception as e:
            logger.warning("Done-marker write failed", key=self.message_key, error=str(e))

    def acquire(
        self,
        key: str,
        keep_waiting: Callable[[], bool],
        *,
        max_wait: float | None = None,
        poll: float = 0.5,
    ) -> Lease:
        """
        Take the lease, polling while it is held and ``keep_waiting()`` is true.

        Waits at most ``max_wait`` (default: one lease TTL plus a margin, enough
        for the lease of a dead holder to expire). Check ``lease.acquired``.
        """
        lease = Lease(self.client, key)
        if lease.try_acquire():
            return lease
        deadline = time.monotonic() + (max_wait if max_wait is not None else lease.ttl + 2)
        while time.monotonic() < deadline and keep_waiting():
            time.sleep(poll)
            if lease.try_acquire():
                return lease
        return lease

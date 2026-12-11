"""
Leases, done markers and countdown hops that keep broker redeliveries from
running pyworkflow work twice (#821).

The Redis these use is replaced by a small in-memory fake that implements the
handful of commands involved (SET NX/PX/EX, GET, EXISTS and the two
compare-and-act scripts), with real expiry.
"""

import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from pyworkflow.celery import lease as lease_mod
from pyworkflow.celery.lease import (
    NOT_BEFORE_HEADER,
    RECHECK_HEADER,
    DeliveryGuard,
    Lease,
    LeaseClient,
    cap_countdown,
    max_countdown,
    not_before,
)


def _task(backend=None, *, task_id="tid", retries=0, redelivered=False, **headers: Any):
    request = SimpleNamespace(
        id=task_id,
        retries=retries,
        delivery_info={"redelivered": redelivered},
        args=["a"],
        kwargs={"k": 1},
        **headers,
    )
    return SimpleNamespace(singleton_backend=backend, request=request, app=None)


# --- leases -----------------------------------------------------------------


def test_lease_excludes_a_second_holder_until_released(fake_lock_backend):
    client = LeaseClient(fake_lock_backend())
    first, second = Lease(client, "k", ttl=5), Lease(client, "k", ttl=5)

    assert first.try_acquire()
    assert not second.try_acquire()
    first.release()
    assert second.try_acquire()
    second.release()


def test_heartbeat_keeps_a_live_holder_s_lease(fake_lock_backend):
    client = LeaseClient(fake_lock_backend())
    holder = Lease(client, "k", ttl=0.6)
    assert holder.try_acquire()
    time.sleep(1.5)  # more than two TTLs: only the heartbeat keeps it alive

    assert not Lease(client, "k", ttl=0.6).try_acquire()
    holder.release()


def test_lease_of_a_dead_holder_expires(fake_lock_backend):
    backend = fake_lock_backend()
    client = LeaseClient(backend)
    # A holder that died: the lease was taken but nothing renews it.
    assert client.try_acquire("k", "dead-token", 0.3)
    assert not Lease(client, "k", ttl=5).try_acquire()
    time.sleep(0.4)

    assert Lease(client, "k", ttl=5).try_acquire()


def test_release_does_not_drop_someone_else_s_lease(fake_lock_backend):
    client = LeaseClient(fake_lock_backend())
    stale = Lease(client, "k", ttl=0.2)
    assert stale.try_acquire()
    stale._stop.set()  # stop renewing: the lease expires and is taken over
    time.sleep(0.3)
    new = Lease(client, "k", ttl=5)
    assert new.try_acquire()

    stale.release()

    assert client.holder("k") == new.token
    new.release()


def test_without_redis_every_lease_is_acquired():
    first, second = Lease(None, "k"), Lease(None, "k")
    assert first.try_acquire() and second.try_acquire()
    first.release()
    second.release()


# --- delivery guard ---------------------------------------------------------


def test_acquire_waits_for_a_finishing_holder(fake_lock_backend):
    backend = fake_lock_backend()
    holder = Lease(LeaseClient(backend), "k", ttl=5)
    assert holder.try_acquire()
    threading.Timer(0.5, holder.release).start()

    lease = DeliveryGuard(_task(backend)).acquire("k", lambda: True, max_wait=5, poll=0.05)

    assert lease.acquired
    lease.release()


def test_acquire_gives_up_when_waiting_makes_no_sense(fake_lock_backend):
    backend = fake_lock_backend()
    holder = Lease(LeaseClient(backend), "k", ttl=5)
    assert holder.try_acquire()

    started = time.monotonic()
    lease = DeliveryGuard(_task(backend)).acquire("k", lambda: False, max_wait=5, poll=0.05)

    assert not lease.acquired
    assert time.monotonic() - started < 1
    holder.release()


def test_acquire_takes_over_once_a_dead_holder_s_lease_expires(fake_lock_backend):
    backend = fake_lock_backend()
    LeaseClient(backend).try_acquire("k", "dead-token", 0.5)

    lease = DeliveryGuard(_task(backend)).acquire("k", lambda: True, max_wait=3, poll=0.05)

    assert lease.acquired
    lease.release()


def test_done_marker_is_per_message_and_retry(fake_lock_backend):
    backend = fake_lock_backend()
    original = DeliveryGuard(_task(backend, task_id="t1", retries=0))
    copy = DeliveryGuard(_task(backend, task_id="t1", retries=0, redelivered=True))
    retry = DeliveryGuard(_task(backend, task_id="t1", retries=1))
    other = DeliveryGuard(_task(backend, task_id="t2", retries=0))

    assert not copy.already_done()
    original.mark_done()

    assert copy.already_done()
    assert not retry.already_done()
    assert not other.already_done()


def test_redelivered_covers_broker_redelivery_and_rechecks():
    assert not DeliveryGuard(_task()).redelivered
    assert DeliveryGuard(_task(redelivered=True)).redelivered
    assert DeliveryGuard(_task(**{RECHECK_HEADER: True})).redelivered


# --- countdown hops ---------------------------------------------------------


def _app(vt: int | None):
    opts = {"visibility_timeout": vt} if vt else {}
    return SimpleNamespace(conf=SimpleNamespace(broker_transport_options=opts))


def test_max_countdown_is_half_the_smallest_visibility_timeout(monkeypatch):
    monkeypatch.delenv("PYWORKFLOW_MAX_COUNTDOWN", raising=False)
    monkeypatch.setattr("celery.current_app", _app(3600))
    assert max_countdown() == 1800
    assert max_countdown(_app(600)) == 300


def test_max_countdown_env_override(monkeypatch):
    monkeypatch.setattr("celery.current_app", _app(3600))
    monkeypatch.setenv("PYWORKFLOW_MAX_COUNTDOWN", "60")
    assert max_countdown() == 60
    monkeypatch.setenv("PYWORKFLOW_MAX_COUNTDOWN", "0")
    assert max_countdown() is None


def test_cap_countdown_splits_long_delays(monkeypatch):
    monkeypatch.delenv("PYWORKFLOW_MAX_COUNTDOWN", raising=False)
    monkeypatch.setattr("celery.current_app", _app(3600))

    assert cap_countdown(60) == (60, None)
    countdown, due = cap_countdown(7200)
    assert countdown == 1800
    assert due == pytest.approx(time.time() + 7200, abs=5)


def test_not_before_reads_the_header():
    assert not_before(SimpleNamespace()) is None
    assert not_before(SimpleNamespace(**{NOT_BEFORE_HEADER: 123.5})) == 123.5
    assert not_before(SimpleNamespace(headers={NOT_BEFORE_HEADER: "7"})) == 7.0


def test_defer_republishes_the_same_message(monkeypatch):
    from celery import Celery

    monkeypatch.delenv("PYWORKFLOW_MAX_COUNTDOWN", raising=False)
    app = Celery("defer-test", set_as_current=False)
    app.conf.broker_transport_options = {"visibility_timeout": 3600}
    monkeypatch.setattr("celery.current_app", app)

    @app.task(bind=True, name="defer_test.task")
    def task(self, *args, **kwargs):
        return None

    sent: dict[str, Any] = {}

    def capture(_task, args=None, kwargs=None, **options):
        sent.update(args=args, kwargs=kwargs, **options)

    monkeypatch.setattr("celery.Task.apply_async", capture, raising=True)
    due = time.time() + 5000
    task.push_request(
        id="t9",
        retries=2,
        args=["a"],
        kwargs={"k": 1},
        delivery_info={"exchange": "", "routing_key": "tenant-a", "priority": 3},
        headers={"x-trace": "abc"},
        **{NOT_BEFORE_HEADER: due},
    )
    try:
        lease_mod.defer(task, 5000, recheck=True)
    finally:
        task.pop_request()

    assert sent["task_id"] == "t9"
    assert sent["retries"] == 2
    assert list(sent["args"]) == ["a"] and sent["kwargs"] == {"k": 1}
    assert sent["countdown"] == 1800
    assert sent["queue"] == "tenant-a"
    assert sent["priority"] == 3
    assert sent["headers"] == {
        "x-trace": "abc",
        RECHECK_HEADER: True,
        NOT_BEFORE_HEADER: due,
    }


def test_done_marker_ttl_follows_the_visibility_timeout(monkeypatch):
    monkeypatch.setattr("celery.current_app", _app(None))
    assert lease_mod.done_marker_ttl(_app(3600)) == 7200
    assert lease_mod.done_marker_ttl(_app(8)) == 3600
    assert lease_mod.done_marker_ttl() == 7200


@pytest.fixture
def keep_current_app():
    """create_celery_app() makes the new app current; restore pyworkflow's."""
    from pyworkflow.celery.app import celery_app

    yield
    celery_app.set_current()


def test_create_celery_app_rejects_a_bad_visibility_timeout(keep_current_app):
    from pyworkflow.celery.app import create_celery_app

    with pytest.raises(ValueError, match="positive"):
        create_celery_app(broker_transport_options={"visibility_timeout": 0})
    with pytest.raises(ValueError, match="number of seconds"):
        create_celery_app(broker_transport_options={"visibility_timeout": "1h"})
    for bad in (float("inf"), float("nan"), -5):
        with pytest.raises(ValueError, match="positive"):
            create_celery_app(broker_transport_options={"visibility_timeout": bad})


def test_create_celery_app_converts_a_numeric_string_visibility_timeout(keep_current_app):
    from pyworkflow.celery.app import create_celery_app

    app = create_celery_app(broker_transport_options={"visibility_timeout": "7200"})
    assert app.conf.broker_transport_options["visibility_timeout"] == 7200.0


def test_non_finite_env_settings_are_ignored(monkeypatch):
    monkeypatch.setattr("celery.current_app", _app(3600))
    monkeypatch.setenv("PYWORKFLOW_LEASE_TTL", "inf")
    assert lease_mod.lease_ttl() == lease_mod.DEFAULT_LEASE_TTL
    monkeypatch.setenv("PYWORKFLOW_LEASE_TTL", "nan")
    assert lease_mod.lease_ttl() == lease_mod.DEFAULT_LEASE_TTL
    monkeypatch.setenv("PYWORKFLOW_MAX_COUNTDOWN", "inf")
    assert max_countdown() == 1800


def test_marker_is_only_written_while_the_lease_is_held(fake_lock_backend):
    backend = fake_lock_backend()
    task = _task(backend, task_id="m1")
    guard = DeliveryGuard(task)
    lease = guard.acquire("pyworkflow:lease:run:r1", lambda: False)
    assert lease.acquired
    try:
        # The lease expired and another delivery took the run over.
        backend.redis._data.pop("pyworkflow:lease:run:r1")
        backend.redis.set("pyworkflow:lease:run:r1", "other", px=60_000)
        guard.mark_done(lease)
        assert not guard.already_done()
    finally:
        lease.release()

    lease = DeliveryGuard(task).acquire("pyworkflow:lease:run:r2", lambda: False)
    try:
        guard.mark_done(lease)
    finally:
        lease.release()
    assert guard.already_done()


def test_create_celery_app_warns_on_a_visibility_timeout_shorter_than_leases(keep_current_app):
    from loguru import logger

    from pyworkflow.celery.app import create_celery_app

    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        create_celery_app(broker_transport_options={"visibility_timeout": 3600})
        assert not any("visibility_timeout is short" in m for m in messages)
        create_celery_app(broker_transport_options={"visibility_timeout": 60})
    finally:
        logger.remove(sink)
    assert any("visibility_timeout is short" in m for m in messages)


# --- retry_after normalisation -------------------------------------------------


def test_retry_after_is_normalised_to_seconds():
    from datetime import UTC, datetime, timedelta, timezone

    from pyworkflow.core.exceptions import RetryableError

    def delay(value: Any) -> int | None:
        return RetryableError("x", retry_after=value).get_retry_delay_seconds()

    assert delay(None) is None
    assert delay(30) == 30
    assert delay(1.5) == 2
    assert delay("2m") == 120
    assert delay(timedelta(seconds=45)) == 45
    naive = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=60)
    assert 59 <= delay(naive) <= 60
    aware = datetime.now(UTC) + timedelta(seconds=60)
    assert 59 <= delay(aware) <= 60
    other_zone = datetime.now(timezone(timedelta(hours=5))) + timedelta(seconds=60)
    assert 59 <= delay(other_zone) <= 60
    assert delay(datetime.now(UTC) - timedelta(seconds=60)) == 0


def test_aware_retry_after_is_not_skewed_by_a_daylight_saving_change():
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    from pyworkflow.core.exceptions import RetryableError

    # 200 days ahead is on the other side of a DST change in New York, so the
    # wall-clock difference in that zone is off by an hour.
    target = (datetime.now(UTC) + timedelta(days=200)).astimezone(ZoneInfo("America/New_York"))
    delay = RetryableError("x", retry_after=target).get_retry_delay_seconds()
    assert delay is not None
    assert abs(delay - 200 * 86400) <= 2

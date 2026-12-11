"""
Broker redelivery of a task whose first delivery is still alive (#821).

With the Redis transport, a message left unacknowledged longer than the
``visibility_timeout`` (a long countdown, or a task running for over an hour) is
delivered again with ``redelivered=True`` while the first delivery is still
running. These tests drive the real Celery task bodies with such deliveries:

- a redelivered copy of a run or step that a live worker holds must not run it
  (no WORKFLOW_INTERRUPTED, no recovery attempt), but re-check later;
- once the holder is dead (its lease expired), the redelivery recovers the run
  exactly as #734 does;
- a copy of a message that was already processed is dropped;
- a delivery that arrives before its due time re-arms itself;
- long countdowns are split into hops the broker can hold.

The Redis used for leases is the in-memory fake from test_execution_lease.
"""

import asyncio
import time
from typing import Any

import pytest

from pyworkflow import step, workflow
from pyworkflow.celery import tasks as celery_tasks
from pyworkflow.celery.lease import (
    DONE_KEY_PREFIX,
    NOT_BEFORE_HEADER,
    RECHECK_HEADER,
    Lease,
    LeaseClient,
    run_lease_key,
    step_lease_key,
)
from pyworkflow.engine.events import EventType
from pyworkflow.serialization.encoder import serialize_args, serialize_kwargs
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import RunStatus, WorkflowRun


@pytest.fixture
def env(monkeypatch, fake_lock_backend):
    """Memory storage, fake lock Redis, captured re-publishes, 3 s leases."""
    monkeypatch.setenv("PYWORKFLOW_LEASE_TTL", "3")
    monkeypatch.delenv("PYWORKFLOW_MAX_COUNTDOWN", raising=False)
    monkeypatch.setattr("celery.current_app", celery_tasks.resume_workflow_task.app)
    storage = InMemoryStorageBackend()
    backend = fake_lock_backend()
    monkeypatch.setattr(celery_tasks, "_get_storage_backend", lambda _config=None: storage)
    for task in (
        celery_tasks.resume_workflow_task,
        celery_tasks.execute_step_task,
        celery_tasks.start_workflow_task,
        celery_tasks.start_child_workflow_task,
    ):
        monkeypatch.setattr(task, "_singleton_backend", backend)

    republished: list[dict[str, Any]] = []
    monkeypatch.setattr("celery.Task.apply_async", lambda _task, **kw: republished.append(kw))
    scheduled: list[dict[str, Any]] = []
    monkeypatch.setattr(
        celery_tasks.resume_workflow_task,
        "apply_async",
        lambda *a, **kw: scheduled.append({"args": a, **kw}),
    )

    class Env:
        pass

    e = Env()
    e.storage, e.backend, e.client = storage, backend, LeaseClient(backend)
    e.republished, e.scheduled = republished, scheduled
    return e


def _run(coro):
    return asyncio.run(coro)


def _make_workflow(name: str, executions: list[str]):
    @step(name=f"{name}_charge", force_local=True)
    async def charge() -> str:
        executions.append("charge")
        return "charged"

    @workflow(name=name)
    async def wf() -> str:
        return await charge()

    return wf


def _create_run(storage, run_id: str, name: str, status: RunStatus) -> None:
    _run(
        storage.create_run(
            WorkflowRun(
                run_id=run_id,
                workflow_name=name,
                status=status,
                input_args=serialize_args(),
                input_kwargs=serialize_kwargs(),
            )
        )
    )


def _deliver(task, *args: Any, task_id: str = "msg-1", redelivered: bool = False, **headers):
    task.push_request(id=task_id, retries=0, delivery_info={"redelivered": redelivered}, **headers)
    try:
        return task.run(*args)
    finally:
        task.pop_request()


def _interrupted(storage, run_id: str) -> list:
    return _run(storage.get_events(run_id, event_types=[EventType.WORKFLOW_INTERRUPTED.value]))


# --- resume_workflow_task ---------------------------------------------------


def test_redelivered_resume_leaves_a_run_held_by_a_live_worker_alone(env):
    executions: list[str] = []
    _make_workflow("vt_live", executions)
    _create_run(env.storage, "run_live", "vt_live", RunStatus.RUNNING)
    holder = Lease(env.client, run_lease_key("run_live"))
    assert holder.try_acquire()  # a live worker is executing the run

    try:
        result = _deliver(celery_tasks.resume_workflow_task, "run_live", redelivered=True)
    finally:
        holder.release()

    assert result is None
    assert executions == []
    run = _run(env.storage.get_run("run_live"))
    assert run.status == RunStatus.RUNNING
    assert run.recovery_attempts == 0
    assert _interrupted(env.storage, "run_live") == []
    # It comes back later as a recheck, in case the holder dies.
    assert len(env.republished) == 1
    assert env.republished[0]["task_id"] == "msg-1"
    assert env.republished[0]["headers"][RECHECK_HEADER] is True


def test_redelivered_resume_recovers_once_the_holder_s_lease_expires(env):
    executions: list[str] = []
    _make_workflow("vt_dead", executions)
    _create_run(env.storage, "run_dead", "vt_dead", RunStatus.RUNNING)
    # The worker that claimed the run died: its lease is no longer renewed.
    env.client.try_acquire(run_lease_key("run_dead"), "dead-holder", 1)

    result = _deliver(celery_tasks.resume_workflow_task, "run_dead", redelivered=True)

    assert result == "charged"
    assert executions == ["charge"]
    run = _run(env.storage.get_run("run_dead"))
    assert run.status == RunStatus.COMPLETED
    assert run.recovery_attempts == 1
    assert len(_interrupted(env.storage, "run_dead")) == 1
    assert env.client.holder(run_lease_key("run_dead")) is None  # released


def test_recheck_recovers_a_run_whose_holder_died_after_the_first_look(env):
    executions: list[str] = []
    _make_workflow("vt_recheck", executions)
    _create_run(env.storage, "run_recheck", "vt_recheck", RunStatus.RUNNING)

    # Not a broker redelivery, but a recheck re-published by an earlier copy.
    result = _deliver(celery_tasks.resume_workflow_task, "run_recheck", **{RECHECK_HEADER: True})

    assert result == "charged"
    assert _run(env.storage.get_run("run_recheck")).recovery_attempts == 1


def test_duplicate_resume_skips_a_running_run_without_waiting(env):
    executions: list[str] = []
    _make_workflow("vt_dup", executions)
    _create_run(env.storage, "run_dup", "vt_dup", RunStatus.RUNNING)
    holder = Lease(env.client, run_lease_key("run_dup"))
    assert holder.try_acquire()

    started = time.monotonic()
    try:
        assert _deliver(celery_tasks.resume_workflow_task, "run_dup") is None
    finally:
        holder.release()

    assert time.monotonic() - started < 2
    assert executions == []
    assert env.republished == []


def test_resume_waits_for_a_holder_that_is_finishing(env):
    executions: list[str] = []
    _make_workflow("vt_finish", executions)
    # The holder already suspended the run and is about to release its lease.
    _create_run(env.storage, "run_finish", "vt_finish", RunStatus.SUSPENDED)
    holder = Lease(env.client, run_lease_key("run_finish"))
    assert holder.try_acquire()
    import threading

    threading.Timer(1.0, holder.release).start()

    result = _deliver(celery_tasks.resume_workflow_task, "run_finish")

    assert result == "charged"
    assert executions == ["charge"]


def test_copy_of_an_already_processed_resume_is_dropped(env):
    executions: list[str] = []
    _make_workflow("vt_done", executions)
    _create_run(env.storage, "run_done", "vt_done", RunStatus.SUSPENDED)
    env.client.mark(f"{DONE_KEY_PREFIX}msg-1:0", 60)

    assert _deliver(celery_tasks.resume_workflow_task, "run_done", redelivered=True) is None

    assert executions == []
    assert _run(env.storage.get_run("run_done")).status == RunStatus.SUSPENDED


def test_processed_resume_marks_its_message_done(env):
    executions: list[str] = []
    _make_workflow("vt_mark", executions)
    _create_run(env.storage, "run_mark", "vt_mark", RunStatus.SUSPENDED)

    _deliver(celery_tasks.resume_workflow_task, "run_mark", task_id="msg-7")

    assert env.client.is_marked(f"{DONE_KEY_PREFIX}msg-7:0")
    # The broker's copy of the same message is now a no-op.
    assert _deliver(celery_tasks.resume_workflow_task, "run_mark", task_id="msg-7") is None
    assert executions == ["charge"]


def test_resume_before_its_due_time_rearms_itself(env):
    executions: list[str] = []
    _make_workflow("vt_early", executions)
    _create_run(env.storage, "run_early", "vt_early", RunStatus.SUSPENDED)
    due = time.time() + 7200

    result = _deliver(celery_tasks.resume_workflow_task, "run_early", **{NOT_BEFORE_HEADER: due})

    assert result is None
    assert executions == []
    assert _run(env.storage.get_run("run_early")).status == RunStatus.SUSPENDED
    assert len(env.republished) == 1
    assert env.republished[0]["headers"][NOT_BEFORE_HEADER] == due
    assert env.republished[0]["countdown"] <= 1800
    assert not env.client.is_marked(f"{DONE_KEY_PREFIX}msg-1:0")


def test_killed_delivery_is_not_marked_done(env):
    """A delivery that dies (BaseException) must stay redeliverable for #734."""

    class Killed(BaseException):
        pass

    @step(name="vt_killed_charge", force_local=True)
    async def charge() -> str:
        raise Killed()

    @workflow(name="vt_killed")
    async def wf() -> str:
        return await charge()

    _create_run(env.storage, "run_killed", "vt_killed", RunStatus.SUSPENDED)

    with pytest.raises(Killed):
        _deliver(celery_tasks.resume_workflow_task, "run_killed")

    assert not env.client.is_marked(f"{DONE_KEY_PREFIX}msg-1:0")
    assert env.client.holder(run_lease_key("run_killed")) is None


# --- start tasks --------------------------------------------------------------


def test_redelivered_start_leaves_a_run_held_by_a_live_worker_alone(env):
    executions: list[str] = []
    _make_workflow("vt_start", executions)
    _create_run(env.storage, "run_start", "vt_start", RunStatus.RUNNING)
    holder = Lease(env.client, run_lease_key("run_start"))
    assert holder.try_acquire()

    try:
        _deliver(
            celery_tasks.start_workflow_task,
            "vt_start",
            serialize_args(),
            serialize_kwargs(),
            "run_start",
            redelivered=True,
        )
    finally:
        holder.release()

    assert executions == []
    assert _run(env.storage.get_run("run_start")).recovery_attempts == 0
    assert _interrupted(env.storage, "run_start") == []


def test_redelivered_child_start_leaves_a_run_held_by_a_live_worker_alone(env):
    executions: list[str] = []
    _make_workflow("vt_child", executions)
    _create_run(env.storage, "run_child", "vt_child", RunStatus.RUNNING)
    holder = Lease(env.client, run_lease_key("run_child"))
    assert holder.try_acquire()

    try:
        _deliver(
            celery_tasks.start_child_workflow_task,
            "vt_child",
            serialize_args(),
            serialize_kwargs(),
            "run_child",
            None,
            "run_parent",
            "child_1",
            True,
            redelivered=True,
        )
    finally:
        holder.release()

    assert executions == []
    assert _run(env.storage.get_run("run_child")).recovery_attempts == 0
    assert _interrupted(env.storage, "run_child") == []


# --- execute_step_task --------------------------------------------------------


def _step_args(run_id: str, step_id: str) -> tuple:
    return ("vt_dispatched", serialize_args(), serialize_kwargs(), run_id, step_id)


def test_redelivered_step_does_not_run_while_its_holder_is_alive(env):
    executions: list[str] = []

    @step(name="vt_dispatched")
    async def dispatched() -> str:
        executions.append("step")
        return "done"

    _create_run(env.storage, "run_step", "vt_any", RunStatus.SUSPENDED)
    holder = Lease(env.client, step_lease_key("run_step", "s1"))
    assert holder.try_acquire()

    try:
        assert (
            _deliver(
                celery_tasks.execute_step_task, *_step_args("run_step", "s1"), redelivered=True
            )
            is None
        )
    finally:
        holder.release()

    assert executions == []
    assert len(env.republished) == 1
    assert env.republished[0]["headers"][RECHECK_HEADER] is True


def test_step_runs_once_its_dead_holder_s_lease_expires(env):
    executions: list[str] = []

    @step(name="vt_dispatched")
    async def dispatched() -> str:
        executions.append("step")
        return "done"

    _create_run(env.storage, "run_step2", "vt_any", RunStatus.SUSPENDED)
    env.client.try_acquire(step_lease_key("run_step2", "s1"), "dead-holder", 1)

    result = _deliver(
        celery_tasks.execute_step_task, *_step_args("run_step2", "s1"), redelivered=True
    )

    assert result == "done"
    assert executions == ["step"]
    assert env.scheduled, "step completion should schedule the workflow resume"


def test_copy_of_an_already_run_step_is_dropped(env):
    executions: list[str] = []

    @step(name="vt_dispatched")
    async def dispatched() -> str:
        executions.append("step")
        return "done"

    _create_run(env.storage, "run_step3", "vt_any", RunStatus.SUSPENDED)
    args = _step_args("run_step3", "s1")

    assert _deliver(celery_tasks.execute_step_task, *args, task_id="m") == "done"
    assert _deliver(celery_tasks.execute_step_task, *args, task_id="m", redelivered=True) is None

    assert executions == ["step"]


# --- countdown hops -----------------------------------------------------------


def test_long_resume_countdown_is_split_into_hops(env, monkeypatch):
    monkeypatch.setitem(
        celery_tasks.resume_workflow_task.app.conf,
        "broker_transport_options",
        {"visibility_timeout": 3600},
    )
    from datetime import UTC, datetime, timedelta

    celery_tasks.schedule_workflow_resumption("run_x", datetime.now(UTC) + timedelta(hours=5))
    celery_tasks.schedule_workflow_resumption("run_y", datetime.now(UTC) + timedelta(minutes=5))

    long_, short = env.scheduled
    assert long_["countdown"] == 1800
    assert long_["headers"][NOT_BEFORE_HEADER] == pytest.approx(time.time() + 5 * 3600, abs=10)
    assert short["countdown"] == pytest.approx(300, abs=2)
    assert "headers" not in short


def test_long_retry_countdown_is_split_into_hops(monkeypatch):
    monkeypatch.delenv("PYWORKFLOW_MAX_COUNTDOWN", raising=False)
    monkeypatch.setattr("celery.current_app", celery_tasks.execute_step_task.app)
    calls: list[dict[str, Any]] = []

    class FakeTask:
        app = celery_tasks.execute_step_task.app

        def retry(self, **kw):
            calls.append(kw)
            return RuntimeError("retry")

    monkeypatch.setitem(FakeTask.app.conf, "broker_transport_options", {"visibility_timeout": 3600})
    exc = ValueError("x")

    celery_tasks._retry_step(FakeTask(), 7200, exc)
    celery_tasks._retry_step(FakeTask(), 30, exc)

    assert calls[0]["countdown"] == 1800
    assert calls[0]["headers"][NOT_BEFORE_HEADER] == pytest.approx(time.time() + 7200, abs=10)
    assert calls[0]["exc"] is exc
    assert calls[1] == {"countdown": 30, "exc": exc}

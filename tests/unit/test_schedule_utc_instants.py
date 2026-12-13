"""Regression guards for schedule run times: storage string comparisons, DST
fall-back cutoffs, backfill windows, expired specs and activation errors."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from celery import Celery

from pyworkflow import workflow
from pyworkflow.celery import scheduler as beat_scheduler
from pyworkflow.celery.tasks import execute_scheduled_workflow_task
from pyworkflow.core import scheduled
from pyworkflow.engine import executor
from pyworkflow.primitives import schedule as primitives
from pyworkflow.scheduler import local
from pyworkflow.storage.file import FileStorageBackend
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import OverlapPolicy, Schedule, ScheduleSpec
from pyworkflow.storage.sqlite import SQLiteStorageBackend
from pyworkflow.utils import schedule as schedule_utils


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 1, 1, 9, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.replace(tzinfo=None) if tz is None else cls.instant.astimezone(tz)

    for module in (schedule_utils, primitives, local, beat_scheduler):
        monkeypatch.setattr(module, "datetime", Clock)
    return Clock


@pytest.fixture
def target():
    @workflow(name="schedule_utc_target")
    async def run():
        return None

    return "schedule_utc_target"


def _wire_scheduler(kind, monkeypatch, clock, storage):
    dispatched = []
    if kind == "local":

        async def start(*args, **kwargs):
            dispatched.append(clock.instant)
            return f"run-{len(dispatched)}"

        monkeypatch.setattr(executor, "start", start)
        return local.LocalScheduler(storage=storage)._tick, dispatched

    def publish(**kwargs):
        dispatched.append(clock.instant)

    monkeypatch.setattr(execute_scheduled_workflow_task, "apply_async", publish)
    beat = beat_scheduler.PyWorkflowScheduler(app=Celery(), lazy=True)
    monkeypatch.setattr(beat, "_get_storage", lambda: storage)
    return beat._process_due_schedules, dispatched


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["local", "beat"])
@pytest.mark.parametrize("backend", ["memory", "file", "sqlite"])
async def test_old_utc_row_does_not_dispatch_again_before_next_instant(
    backend, kind, tmp_path, clock, monkeypatch, target
):
    if backend == "memory":
        storage = InMemoryStorageBackend()
    elif backend == "file":
        storage = FileStorageBackend(base_path=str(tmp_path))
    else:
        storage = SQLiteStorageBackend(db_path=str(tmp_path / "schedules.db"))
        await storage.connect()

    try:
        old_due = clock.instant  # A UTC successor persisted by main.
        spec = ScheduleSpec(cron="0 9 * * *", timezone="America/Los_Angeles")
        await storage.create_schedule(
            Schedule(
                schedule_id="review",
                workflow_name=target,
                spec=spec,
                overlap_policy=OverlapPolicy.ALLOW_ALL,
                next_run_time=old_due,
            )
        )
        tick, dispatched = _wire_scheduler(kind, monkeypatch, clock, storage)
        await tick()
        for seconds in (1, 2, 60):
            clock.instant = old_due + timedelta(seconds=seconds)
            await tick()
        assert dispatched == [old_due]
    finally:
        if backend == "sqlite":
            await storage.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["local", "beat"])
async def test_second_fall_back_occurrence_does_not_pass_naive_end_at(
    kind, clock, monkeypatch, target
):
    storage = InMemoryStorageBackend()
    clock.instant = datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    first = clock.instant
    await storage.create_schedule(
        Schedule(
            schedule_id="fall",
            workflow_name=target,
            spec=ScheduleSpec(
                cron="30 1 * * *",
                timezone="America/New_York",
                # Ambiguous naive time uses the first fold: 05:45 UTC.
                end_at=datetime(2026, 11, 1, 1, 45),
            ),
            next_run_time=first,
        )
    )
    tick, dispatched = _wire_scheduler(kind, monkeypatch, clock, storage)
    await tick()
    clock.instant = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    await tick()
    assert dispatched == [first]


def test_utc_backfill_window_never_repeats_a_fall_back_instant():
    times = schedule_utils.calculate_backfill_times(
        ScheduleSpec(cron="30 1 * * *", timezone="America/New_York"),
        datetime(2026, 11, 1, 4, tzinfo=UTC),
        datetime(2026, 11, 1, 8, tzinfo=UTC),
    )
    utc_times = [run.astimezone(UTC) for run in times]
    assert len(utc_times) == len(set(utc_times))


@pytest.mark.asyncio
async def test_activation_propagates_storage_value_error(monkeypatch):
    monkeypatch.setattr(scheduled, "_scheduled_workflows", {})

    @scheduled.scheduled_workflow(name="schedule_utc_storage_failure", cron="0 9 * * *")
    async def run():
        return None

    class FaultyStorage(InMemoryStorageBackend):
        async def create_schedule(self, schedule):
            raise ValueError(f"Storage rejected {schedule.schedule_id}")

    with pytest.raises(ValueError, match="Storage rejected auto_schedule_utc_storage_failure"):
        await scheduled.activate_scheduled_workflows(storage=FaultyStorage())


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_expired_cron_still_validates_jitter(operation, clock, target):
    # Every field of a new or changed spec is validated (#846), even one the
    # first next-run computation would not reach.
    storage = InMemoryStorageBackend()
    spec = ScheduleSpec(cron="0 9 * * *", end_at=clock.instant - timedelta(days=1), jitter="bad")
    if operation == "update":
        await primitives.create_schedule(
            target, ScheduleSpec(cron="0 9 * * *"), schedule_id="review", storage=storage
        )
        with pytest.raises(ValueError, match="Invalid schedule jitter"):
            await primitives.update_schedule("review", spec=spec, storage=storage)
    else:
        with pytest.raises(ValueError, match="Invalid schedule jitter"):
            await primitives.create_schedule(target, spec, storage=storage)


@pytest.mark.asyncio
async def test_expired_cron_with_valid_jitter_has_no_next_run(clock, target):
    spec = ScheduleSpec(cron="0 9 * * *", end_at=clock.instant - timedelta(days=1), jitter="30s")
    saved = await primitives.create_schedule(target, spec, storage=InMemoryStorageBackend())
    assert saved.next_run_time is None


@pytest.mark.asyncio
async def test_manually_triggering_a_cron_does_not_save_future_run_as_due(tmp_path, clock, target):
    storage = FileStorageBackend(base_path=str(tmp_path))
    await storage.create_schedule(
        Schedule(
            schedule_id="manual",
            workflow_name=target,
            spec=ScheduleSpec(cron="0 9 * * *", timezone="America/Los_Angeles"),
        )
    )

    async def start(*args, **kwargs):
        return "manual-run"

    with patch.object(executor, "start", start):
        await primitives.trigger_schedule("manual", storage=storage)
    assert not await storage.get_due_schedules(clock.instant + timedelta(seconds=1))


@pytest.mark.asyncio
async def test_due_schedule_order_uses_instants_across_fall_back():
    storage = InMemoryStorageBackend()
    spec_timezone = "America/New_York"
    for schedule_id, minute, now_hour in [("early", 45, 5), ("late", 15, 6)]:
        spec = ScheduleSpec(cron=f"{minute} * * * *", timezone=spec_timezone)
        now = datetime(2026, 11, 1, now_hour, 0, tzinfo=UTC)
        await storage.create_schedule(
            Schedule(
                schedule_id=schedule_id,
                workflow_name="test",
                spec=spec,
                next_run_time=schedule_utils.calculate_next_run_time(spec, now=now),
            )
        )
    due = await storage.get_due_schedules(datetime(2026, 11, 1, 7, tzinfo=UTC))
    assert [schedule.schedule_id for schedule in due] == ["early", "late"]

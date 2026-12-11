"""Schedule creation and dispatch: one clock reading, the schedule's own timezone,
and activation that survives one invalid decorator."""

from datetime import UTC, datetime, timedelta, tzinfo
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest
from celery import Celery

from pyworkflow import workflow
from pyworkflow.celery import scheduler as beat_scheduler
from pyworkflow.celery.tasks import execute_scheduled_workflow_task
from pyworkflow.core import scheduled
from pyworkflow.engine import executor
from pyworkflow.primitives import schedule as primitives
from pyworkflow.scheduler import local
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import Schedule, ScheduleSpec
from pyworkflow.utils import schedule as schedule_utils


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 1, 1, tzinfo=UTC)

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            if tz is None:
                return cls.instant.replace(tzinfo=None)
            return cls.instant.astimezone(tz)

    for module in (schedule_utils, primitives, local, beat_scheduler):
        monkeypatch.setattr(module, "datetime", Clock)
    return Clock


@pytest.fixture
def target():
    @workflow(name="schedule_review_target")
    async def run():
        return None

    return "schedule_review_target"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_random_cron_cannot_pass_validation_and_be_saved_dead(
    clock, target, monkeypatch, operation
):
    storage = InMemoryStorageBackend()
    if operation == "update":
        await primitives.create_schedule(
            target, ScheduleSpec(cron="0 0 * * *"), schedule_id="review", storage=storage
        )

    # croniter's random expansion is ((draw >> field_index) % span) + lower.
    # Day-of-month is field 2. First two parses draw 28; the third draws 31.
    monkeypatch.setattr(schedule_utils.random, "randint", Mock(side_effect=[0, 0, 12]))
    spec = ScheduleSpec(cron="0 0 R(28-31) 2 *")
    if operation == "update":
        await primitives.update_schedule("review", spec=spec, storage=storage)
    else:
        await primitives.create_schedule(target, spec, schedule_id="review", storage=storage)

    saved = await storage.get_schedule("review")
    assert saved is not None
    assert saved.next_run_time == datetime(2026, 2, 28, tzinfo=UTC)


@pytest.mark.asyncio
async def test_valid_decorated_schedule_activates_after_rejected_one(clock, monkeypatch):
    monkeypatch.setattr(scheduled, "_scheduled_workflows", {})

    @scheduled.scheduled_workflow(name="schedule_review_bad", cron="0 0 31/5 2 *")
    async def legacy():
        return None

    @scheduled.scheduled_workflow(name="schedule_review_good", cron="* * * * *")
    async def valid():
        return None

    storage = InMemoryStorageBackend()
    beat = beat_scheduler.PyWorkflowScheduler(app=Celery(), lazy=True)
    monkeypatch.setattr(beat, "_get_storage", lambda: storage)

    await beat._do_activate_schedules()

    assert await storage.get_schedule("auto_schedule_review_bad") is None
    assert await storage.get_schedule("auto_schedule_review_good") is not None


@pytest.mark.asyncio
async def test_last_occurrence_expiring_during_creation_does_not_save_dead_cron(
    clock, target, monkeypatch
):
    last = datetime(2026, 1, 1, tzinfo=UTC)
    instants = iter([last - timedelta(microseconds=1), last])

    def now(tz=None):
        instant = next(instants, last)
        return instant.astimezone(tz)

    monkeypatch.setattr(clock, "now", now)
    saved = await primitives.create_schedule(
        target, ScheduleSpec(cron="0 0 1 1 * 0 2026"), storage=InMemoryStorageBackend()
    )
    assert saved.next_run_time == last


@pytest.mark.asyncio
async def test_future_aware_start_uses_schedule_timezone_for_validation(clock, target):
    clock.instant = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)
    spec = ScheduleSpec(
        cron="0 0 1 1 * 0 2027",
        timezone="America/Los_Angeles",
        start_at=datetime(2027, 1, 1, 1, tzinfo=UTC),
    )
    saved = await primitives.create_schedule(target, spec, storage=InMemoryStorageBackend())
    assert saved.next_run_time == datetime(2027, 1, 1, 8, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("scheduler_type", ["local", "beat"])
async def test_daily_cron_does_not_dispatch_twice_on_same_local_date(
    clock, target, monkeypatch, scheduler_type
):
    storage = InMemoryStorageBackend()
    await storage.create_schedule(
        Schedule(
            schedule_id="review",
            workflow_name=target,
            spec=ScheduleSpec(cron="0 9 * * *", timezone="Asia/Tokyo"),
            next_run_time=clock.instant,
        )
    )
    dispatched = []
    tokyo = ZoneInfo("Asia/Tokyo")

    if scheduler_type == "local":

        async def start(*args, **kwargs):
            dispatched.append(clock.instant.astimezone(tokyo))
            return "review-run"

        monkeypatch.setattr(executor, "start", start)
        tick = local.LocalScheduler(storage=storage)._tick
    else:

        def publish(**kwargs):
            dispatched.append(clock.instant.astimezone(tokyo))

        monkeypatch.setattr(execute_scheduled_workflow_task, "apply_async", publish)
        beat = beat_scheduler.PyWorkflowScheduler(app=Celery(), lazy=True)
        monkeypatch.setattr(beat, "_get_storage", lambda: storage)
        tick = beat._process_due_schedules

    await tick()
    clock.instant += timedelta(hours=9)
    await tick()
    assert dispatched == [datetime(2026, 1, 1, 9, tzinfo=tokyo)]


@pytest.mark.asyncio
async def test_zero_jitter_does_not_shift_the_next_occurrence_back_an_hour(
    clock, target, monkeypatch
):
    clock.instant = datetime(2026, 11, 1, 5, 45, tzinfo=UTC)
    monkeypatch.setattr(schedule_utils.random, "randint", Mock(return_value=0))
    spec = ScheduleSpec(cron="30 1 * * *", timezone="America/New_York", jitter="1s")
    saved = await primitives.create_schedule(target, spec, storage=InMemoryStorageBackend())

    assert saved.next_run_time is not None
    assert saved.next_run_time.astimezone(UTC) == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        # 01:30 EDT has fired; the repeated 01:30 (EST) is still ahead.
        (datetime(2026, 11, 1, 5, 31, tzinfo=UTC), datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
        # Both 01:30s have fired; next is tomorrow, not an earlier instant.
        (datetime(2026, 11, 1, 6, 31, tzinfo=UTC), datetime(2026, 11, 2, 6, 30, tzinfo=UTC)),
    ],
)
def test_scheduler_clock_in_utc_moves_forward_across_fall_back(now, expected):
    spec = ScheduleSpec(cron="30 1 * * *", timezone="America/New_York")
    next_run = schedule_utils.calculate_next_run_time(spec, now=now)
    assert next_run is not None
    # Compare in UTC: an aware time with fold=1 never equals one in another zone.
    assert next_run.astimezone(UTC) == expected

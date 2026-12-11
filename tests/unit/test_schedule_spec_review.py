"""Schedule creation computes its first run once, from one clock reading, and
activation survives one invalid decorator."""

from datetime import UTC, datetime, timedelta, tzinfo
from unittest.mock import Mock

import pytest
from celery import Celery

from pyworkflow import workflow
from pyworkflow.celery import scheduler as beat_scheduler
from pyworkflow.core import scheduled
from pyworkflow.primitives import schedule as primitives
from pyworkflow.scheduler import local
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import ScheduleSpec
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
async def test_invalid_cron_with_braces_does_not_break_activation_logging(monkeypatch):
    monkeypatch.setattr(scheduled, "_scheduled_workflows", {})

    @scheduled.scheduled_workflow(name="schedule_review_braces", cron="0 {hour} * * *")
    async def invalid():
        return None

    @scheduled.scheduled_workflow(name="schedule_review_after_braces", cron="0 9 * * *")
    async def valid():
        return None

    created = await scheduled.activate_scheduled_workflows(storage=InMemoryStorageBackend())

    assert created == ["auto_schedule_review_after_braces"]

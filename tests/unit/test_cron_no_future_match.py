"""
Cron expressions that can never match again.

croniter 7 raises ``CroniterBadDateError`` for these where croniter 6
mis-expanded some of them (``"0 0 31/5 2 *"`` used to fire on 1 February).
A schedule stored with such an expression must stop instead of re-firing on
every scheduler tick, and must not block other due schedules.
"""

from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import pytest
from celery import Celery

import pyworkflow
from pyworkflow import workflow
from pyworkflow.celery import scheduler as beat_scheduler
from pyworkflow.celery.tasks import execute_scheduled_workflow_task
from pyworkflow.primitives.schedule import create_schedule
from pyworkflow.scheduler import LocalScheduler
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import Schedule, ScheduleSpec
from pyworkflow.utils.schedule import calculate_next_run_time, validate_cron_expression

NEVER_MATCHES = ["0 0 31 2 *", "0 0 31/5 2 *", "0 0 30 2 *"]


@pytest.mark.parametrize("expression", NEVER_MATCHES)
def test_next_run_time_is_none_when_cron_never_matches(expression: str) -> None:
    spec = ScheduleSpec(cron=expression)

    assert calculate_next_run_time(spec, now=datetime(2026, 1, 1, tzinfo=UTC)) is None


@pytest.mark.parametrize("expression", NEVER_MATCHES)
def test_validate_rejects_cron_that_never_matches(expression: str) -> None:
    assert validate_cron_expression(expression) is False


def test_validate_still_accepts_sparse_but_reachable_cron() -> None:
    # 29 February only occurs in leap years but is still reachable.
    assert validate_cron_expression("0 0 29 2 *") is True


@pytest.mark.asyncio
async def test_create_schedule_rejects_cron_that_never_matches() -> None:
    @workflow(name="cron_no_future_match_create")
    async def target() -> None:
        return None

    storage = InMemoryStorageBackend()

    with pytest.raises(ValueError, match="Invalid cron expression"):
        await create_schedule(
            "cron_no_future_match_create", ScheduleSpec(cron="0 0 31/5 2 *"), storage=storage
        )


@pytest.mark.asyncio
async def test_stored_unmatchable_schedule_stops_and_does_not_block_others() -> None:
    counts = {"stale": 0, "valid": 0}

    @workflow(name="cron_no_future_match_counter")
    async def counter(tag: str) -> None:
        counts[tag] += 1

    storage = InMemoryStorageBackend()
    pyworkflow.configure(storage=storage, default_runtime="local")
    try:
        now = datetime.now(UTC)
        # A schedule stored before the upgrade, whose expression no longer has a
        # next match, is due first; a valid schedule is due right behind it.
        for schedule_id, expression, age in [
            ("stale", "0 0 31/5 2 *", 120),
            ("valid", "* * * * *", 60),
        ]:
            await storage.create_schedule(
                Schedule(
                    schedule_id=schedule_id,
                    workflow_name="cron_no_future_match_counter",
                    spec=ScheduleSpec(cron=expression),
                    kwargs=f'{{"tag": "{schedule_id}"}}',
                    next_run_time=now - timedelta(seconds=age),
                )
            )

        scheduler = LocalScheduler(storage=storage)
        await scheduler._tick()
        await scheduler._tick()

        assert counts == {"stale": 1, "valid": 1}
        stale = await storage.get_schedule("stale")
        assert stale is not None
        assert stale.next_run_time is None
    finally:
        pyworkflow.reset_config()


@pytest.mark.asyncio
async def test_beat_exhausts_stored_cron_and_keeps_dispatching_valid_cron(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 11, 9, 0, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz)

    storage = InMemoryStorageBackend()
    scheduler = beat_scheduler.PyWorkflowScheduler(app=Celery(), lazy=True)
    monkeypatch.setattr(beat_scheduler, "datetime", Clock)
    monkeypatch.setattr(scheduler, "_get_storage", lambda: storage)
    dispatched: list[str] = []

    def publish(*, kwargs: dict[str, Any], queue: str) -> None:
        assert queue == "pyworkflow.schedules"
        dispatched.append(kwargs["schedule_id"])

    monkeypatch.setattr(execute_scheduled_workflow_task, "apply_async", publish)
    for schedule_id, expression, age in [
        ("stale", "0 0 31/5 2 *", 120),
        ("valid", "* * * * *", 60),
    ]:
        await storage.create_schedule(
            Schedule(
                schedule_id=schedule_id,
                workflow_name="target",
                spec=ScheduleSpec(cron=expression),
                next_run_time=now - timedelta(seconds=age),
            )
        )

    await scheduler._process_due_schedules()
    stale = await storage.get_schedule("stale")
    assert stale is not None
    assert stale.next_run_time is None

    now += timedelta(minutes=1)
    await scheduler._process_due_schedules()
    assert dispatched == ["stale", "valid", "valid"]

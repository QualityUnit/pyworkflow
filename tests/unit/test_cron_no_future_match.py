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
from pyworkflow import config as pyworkflow_config
from pyworkflow import workflow
from pyworkflow.celery import scheduler as beat_scheduler
from pyworkflow.celery.tasks import execute_scheduled_workflow_task
from pyworkflow.primitives import schedule as schedule_primitives
from pyworkflow.primitives.schedule import create_schedule, update_schedule
from pyworkflow.scheduler import LocalScheduler
from pyworkflow.scheduler import local as local_scheduler
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import Schedule, ScheduleSpec
from pyworkflow.utils import schedule as schedule_utils
from pyworkflow.utils.schedule import calculate_next_run_time, validate_cron_expression

NEVER_MATCHES = ["0 0 31 2 *", "0 0 31/5 2 *", "0 0 30 2 *"]


@pytest.mark.parametrize("expression", NEVER_MATCHES)
def test_next_run_time_is_none_when_cron_never_matches(expression: str) -> None:
    spec = ScheduleSpec(cron=expression)

    assert calculate_next_run_time(spec, now=datetime(2026, 1, 1, tzinfo=UTC)) is None


@pytest.mark.parametrize("expression", NEVER_MATCHES)
def test_validate_checks_syntax_only(expression: str) -> None:
    # Reachability depends on the schedule's timezone and start_at, so it is
    # checked by create_schedule()/update_schedule() with the full spec.
    assert validate_cron_expression(expression) is True


def test_legacy_non_ascii_whitespace_keeps_its_meaning() -> None:
    # croniter 7 rejects a no-break space that croniter 6 accepted.
    expression = "0\N{NO-BREAK SPACE}9 * * *"
    now = datetime(2026, 1, 1, tzinfo=UTC)

    assert validate_cron_expression(expression) is True
    assert calculate_next_run_time(ScheduleSpec(cron=expression), now=now) == datetime(
        2026, 1, 1, 9, tzinfo=UTC
    )


def test_unparseable_stored_cron_has_no_next_run() -> None:
    # Non-ASCII digits were accepted by croniter 6 and are rejected by 7.
    spec = ScheduleSpec(cron="\N{ARABIC-INDIC DIGIT ZERO} 9 * * *")

    assert calculate_next_run_time(spec, now=datetime(2026, 1, 1, tzinfo=UTC)) is None


@pytest.mark.asyncio
async def test_create_schedule_rejects_cron_that_never_matches() -> None:
    @workflow(name="cron_no_future_match_create")
    async def target() -> None:
        return None

    storage = InMemoryStorageBackend()

    with pytest.raises(ValueError, match="no future run time"):
        await create_schedule(
            "cron_no_future_match_create", ScheduleSpec(cron="0 0 31/5 2 *"), storage=storage
        )


@pytest.mark.asyncio
async def test_stored_unmatchable_schedule_stops_and_does_not_block_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts = {"stale": 0, "valid": 0}

    @workflow(name="cron_no_future_match_counter")
    async def counter(tag: str) -> None:
        counts[tag] += 1

    # Freeze the clock so both ticks fall in the same minute.
    now = datetime(2026, 12, 11, 9, 0, 30, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return now if tz is None else now.astimezone(tz)

    for module in (local_scheduler, schedule_utils, schedule_primitives):
        monkeypatch.setattr(module, "datetime", Clock)
    # Install a fresh config; monkeypatch puts the previous one back untouched.
    monkeypatch.setattr(pyworkflow_config, "_config", None)
    monkeypatch.setattr(pyworkflow_config, "_config_loaded_from_yaml", False)

    storage = InMemoryStorageBackend()
    pyworkflow.configure(storage=storage, default_runtime="local")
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


@pytest.mark.asyncio
async def test_create_rejects_cron_whose_only_run_is_before_start_at() -> None:
    @workflow(name="cron_no_future_match_start_at")
    async def target() -> None:
        return None

    spec = ScheduleSpec(cron="0 0 1 1 * 0 2027", start_at=datetime(2028, 1, 1, tzinfo=UTC))

    with pytest.raises(ValueError, match="no future run time"):
        await create_schedule(
            "cron_no_future_match_start_at", spec, storage=InMemoryStorageBackend()
        )


@pytest.mark.asyncio
async def test_create_uses_schedule_timezone_for_reachability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 00:30 UTC on 1 Jan 2027 is still 31 Dec 2026 in Los Angeles, so the
    # 2027-only midnight run is ahead.
    now = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr(schedule_utils, "datetime", Clock)

    @workflow(name="cron_no_future_match_tz")
    async def target() -> None:
        return None

    spec = ScheduleSpec(cron="0 0 1 1 * 0 2027", timezone="America/Los_Angeles")
    schedule = await create_schedule(
        "cron_no_future_match_tz", spec, storage=InMemoryStorageBackend()
    )

    assert schedule.next_run_time == datetime(2027, 1, 1, 8, tzinfo=UTC)


@pytest.mark.asyncio
async def test_update_rejects_cron_with_no_future_run() -> None:
    @workflow(name="cron_no_future_match_update")
    async def target() -> None:
        return None

    storage = InMemoryStorageBackend()
    schedule = await create_schedule(
        "cron_no_future_match_update", ScheduleSpec(cron="* * * * *"), storage=storage
    )

    with pytest.raises(ValueError, match="no future run time"):
        await update_schedule(
            schedule.schedule_id, spec=ScheduleSpec(cron="0 0 31 2 *"), storage=storage
        )
    unchanged = await storage.get_schedule(schedule.schedule_id)
    assert unchanged is not None
    assert unchanged.spec.cron == "* * * * *"


@pytest.mark.asyncio
async def test_unparseable_stored_cron_does_not_fire_every_tick() -> None:
    calls: list[str] = []

    @workflow(name="cron_no_future_match_unparseable")
    async def target() -> None:
        calls.append("ran")

    storage = InMemoryStorageBackend()
    pyworkflow.configure(storage=storage, default_runtime="local")
    try:
        await storage.create_schedule(
            Schedule(
                schedule_id="unparseable",
                workflow_name="cron_no_future_match_unparseable",
                spec=ScheduleSpec(cron="\N{ARABIC-INDIC DIGIT ZERO} 0 * * *"),
                next_run_time=datetime.now(UTC) - timedelta(minutes=3),
            )
        )
        scheduler = LocalScheduler(storage=storage)
        await scheduler._tick()
        await scheduler._tick()

        assert len(calls) <= 1
        assert not await storage.get_due_schedules(datetime.now(UTC))
    finally:
        pyworkflow.reset_config()

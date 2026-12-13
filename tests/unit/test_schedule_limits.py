"""
Limits on schedule specs (#846) and next-run ordering in trigger_schedule (#553).

New or changed specs are validated: a minimum interval, a maximum interval and
jitter, ASCII digits only, at most one run a minute from a cron unless
``allow_schedule_seconds`` is enabled, and calendar fields in range. A spec
already stored that can't produce a next run time pauses its schedule instead
of failing, and staying due, on every scheduler tick.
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
from pyworkflow.core.exceptions import InvalidScheduleError, RetryableError
from pyworkflow.primitives.schedule import (
    create_schedule,
    resume_schedule,
    trigger_schedule,
    update_schedule,
)
from pyworkflow.scheduler import LocalScheduler
from pyworkflow.storage.memory import InMemoryStorageBackend
from pyworkflow.storage.schemas import CalendarSpec, Schedule, ScheduleSpec, ScheduleStatus
from pyworkflow.utils.duration import parse_duration
from pyworkflow.utils.schedule import (
    MAX_CALENDAR_ENTRIES,
    MAX_CRON_LENGTH,
    calculate_next_run_time,
    set_next_run_time_or_pause,
    validate_cron_expression,
    validate_schedule_spec,
)

WORKFLOW = "schedule_limits_target"
RUNS: list[str] = []


@pytest.fixture(autouse=True)
def fresh_config(monkeypatch: pytest.MonkeyPatch):
    # Install a fresh config; monkeypatch puts the previous one back untouched.
    monkeypatch.setattr(pyworkflow_config, "_config", None)
    monkeypatch.setattr(pyworkflow_config, "_config_loaded_from_yaml", False)
    monkeypatch.delenv("PYWORKFLOW_ALLOW_SCHEDULE_SECONDS", raising=False)
    RUNS.clear()

    @workflow(name=WORKFLOW)
    async def target() -> None:
        RUNS.append("ran")

    yield


@pytest.fixture
def storage() -> InMemoryStorageBackend:
    storage = InMemoryStorageBackend()
    pyworkflow.configure(storage=storage, default_runtime="local")
    return storage


# --- duration parsing --------------------------------------------------------


def test_duration_parsing_accepts_ascii_digits_only() -> None:
    assert parse_duration("10s") == 10
    with pytest.raises(ValueError):
        parse_duration("\N{ARABIC-INDIC DIGIT ONE}\N{ARABIC-INDIC DIGIT ZERO}s")
    with pytest.raises(ValueError):
        parse_duration("\N{FULLWIDTH DIGIT FIVE}m")
    with pytest.raises(ValueError):
        RetryableError("x", retry_after="\N{ARABIC-INDIC DIGIT FIVE}s").get_retry_delay_seconds()


def test_zero_duration_still_parses_outside_schedules() -> None:
    # sleep("0s") and similar keep working; the minimum applies to schedules.
    assert parse_duration("0s") == 0


# --- cron --------------------------------------------------------------------


@pytest.mark.parametrize("expression", ["* * * * * *", "*/5 * * * * *", "0 0 * * * 0-30"])
def test_cron_firing_more_than_once_a_minute_needs_opt_in(expression: str) -> None:
    assert not validate_cron_expression(expression)
    assert validate_cron_expression(expression, allow_seconds=True)


@pytest.mark.parametrize("expression", ["* * * * *", "0 9 * * * 30", "0 0 1 1 * 0 2027"])
def test_cron_with_at_most_one_run_a_minute_is_valid(expression: str) -> None:
    assert validate_cron_expression(expression)


def test_overlong_cron_is_invalid() -> None:
    expression = "0 " + ",".join(["1"] * MAX_CRON_LENGTH) + " * * *"
    assert not validate_cron_expression(expression)
    with pytest.raises(InvalidScheduleError, match="longer than"):
        validate_schedule_spec(ScheduleSpec(cron=expression))


@pytest.mark.asyncio
async def test_create_rejects_per_second_cron_unless_enabled(storage) -> None:
    with pytest.raises(InvalidScheduleError, match="more than once a minute"):
        await create_schedule(WORKFLOW, ScheduleSpec(cron="* * * * * *"), storage=storage)

    pyworkflow.configure(allow_schedule_seconds=True)
    schedule = await create_schedule(WORKFLOW, ScheduleSpec(cron="* * * * * *"), storage=storage)
    assert schedule.next_run_time is not None


def test_allow_schedule_seconds_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYWORKFLOW_ALLOW_SCHEDULE_SECONDS", "true")
    assert pyworkflow_config.get_config().allow_schedule_seconds is True


# --- interval and jitter -----------------------------------------------------


@pytest.mark.parametrize(
    ("interval", "message"),
    [
        ("0s", "shorter than the minimum"),
        ("9s", "shorter than the minimum"),
        ("367d", "outside"),
        ("99999999999999999999w", "outside"),
        ("\N{ARABIC-INDIC DIGIT ONE}\N{ARABIC-INDIC DIGIT ZERO}m", "Invalid schedule interval"),
        ("5 minutes", "Invalid schedule interval"),
    ],
)
@pytest.mark.asyncio
async def test_create_rejects_out_of_range_interval(storage, interval: str, message: str) -> None:
    with pytest.raises(InvalidScheduleError, match=message):
        await create_schedule(WORKFLOW, ScheduleSpec(interval=interval), storage=storage)
    assert await storage.list_schedules() == []


@pytest.mark.asyncio
async def test_interval_limits_accept_documented_values(storage) -> None:
    for interval in ["10s", "30s", "5m", "1d", "52w", "366d"]:
        await create_schedule(WORKFLOW, ScheduleSpec(interval=interval), storage=storage)


@pytest.mark.asyncio
async def test_opt_in_lowers_minimum_interval_to_one_second(storage) -> None:
    pyworkflow.configure(allow_schedule_seconds=True)
    await create_schedule(WORKFLOW, ScheduleSpec(interval="1s"), storage=storage)
    with pytest.raises(InvalidScheduleError, match="shorter than the minimum of 1s"):
        await create_schedule(WORKFLOW, ScheduleSpec(interval="0s"), storage=storage)


@pytest.mark.parametrize("jitter", ["367d", "99999999999999999999w", "\N{FULLWIDTH DIGIT FIVE}s"])
@pytest.mark.asyncio
async def test_create_rejects_bad_jitter(storage, jitter: str) -> None:
    with pytest.raises(InvalidScheduleError, match="jitter"):
        await create_schedule(
            WORKFLOW, ScheduleSpec(cron="0 9 * * *", jitter=jitter), storage=storage
        )


@pytest.mark.asyncio
async def test_update_applies_the_same_limits(storage) -> None:
    schedule = await create_schedule(WORKFLOW, ScheduleSpec(interval="5m"), storage=storage)
    with pytest.raises(InvalidScheduleError):
        await update_schedule(
            schedule.schedule_id, spec=ScheduleSpec(interval="0s"), storage=storage
        )
    unchanged = await storage.get_schedule(schedule.schedule_id)
    assert unchanged is not None
    assert unchanged.spec.interval == "5m"


# --- calendar and timezone ---------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        CalendarSpec(hour=24),
        CalendarSpec(minute=60),
        CalendarSpec(second=-1),
        CalendarSpec(day_of_month=0),
        CalendarSpec(month=13),
        CalendarSpec(day_of_week=7),
        CalendarSpec(day_of_month=31, month=2),
        CalendarSpec(day_of_month=31, month=4),
        CalendarSpec(hour=True),
        CalendarSpec(hour="9"),  # type: ignore[arg-type]
    ],
)
def test_calendar_fields_must_be_in_range(entry: CalendarSpec) -> None:
    with pytest.raises(InvalidScheduleError, match="Calendar"):
        validate_schedule_spec(ScheduleSpec(calendar=[entry]))


def test_calendar_entry_count_is_limited() -> None:
    validate_schedule_spec(ScheduleSpec(calendar=[CalendarSpec()] * MAX_CALENDAR_ENTRIES))
    with pytest.raises(InvalidScheduleError, match="more than"):
        validate_schedule_spec(ScheduleSpec(calendar=[CalendarSpec()] * (MAX_CALENDAR_ENTRIES + 1)))


def test_calendar_leap_day_is_valid() -> None:
    validate_schedule_spec(ScheduleSpec(calendar=[CalendarSpec(day_of_month=29, month=2)]))


@pytest.mark.parametrize("timezone", ["Not/AZone", "../../etc/passwd", ""])
def test_unknown_timezone_is_rejected(timezone: str) -> None:
    with pytest.raises(InvalidScheduleError, match="timezone"):
        validate_schedule_spec(ScheduleSpec(cron="0 9 * * *", timezone=timezone))


# --- stored specs: next-run computation never raises -------------------------


def _stored(spec: ScheduleSpec, **overrides: Any) -> Schedule:
    fields: dict[str, Any] = {
        "schedule_id": "stored",
        "workflow_name": WORKFLOW,
        "spec": spec,
        "next_run_time": datetime.now(UTC) - timedelta(minutes=1),
    }
    fields.update(overrides)
    return Schedule(**fields)


def test_zero_interval_raises_value_error_not_zero_division() -> None:
    past = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="must be positive"):
        calculate_next_run_time(ScheduleSpec(interval="0s"), last_run=past, now=past)


@pytest.mark.parametrize(
    "spec",
    [
        ScheduleSpec(interval="0s"),
        ScheduleSpec(cron="0 9 * * *", jitter="99999999999w"),
        ScheduleSpec(calendar=[CalendarSpec(hour=25)]),
        ScheduleSpec(interval="5m", timezone="Not/AZone"),
    ],
)
def test_stored_spec_that_cannot_produce_a_next_run_pauses(spec: ScheduleSpec) -> None:
    schedule = _stored(spec)
    now = datetime.now(UTC)

    assert (
        set_next_run_time_or_pause(schedule, last_run=now - timedelta(minutes=5), now=now) is False
    )
    assert schedule.status == ScheduleStatus.PAUSED
    assert schedule.next_run_time is None


def test_valid_stored_spec_is_advanced() -> None:
    schedule = _stored(ScheduleSpec(interval="5m"))
    now = datetime(2026, 1, 1, tzinfo=UTC)

    assert set_next_run_time_or_pause(schedule, last_run=now, now=now) is True
    assert schedule.status == ScheduleStatus.ACTIVE
    assert schedule.next_run_time == now + timedelta(minutes=5)


@pytest.mark.asyncio
async def test_beat_pauses_broken_schedule_and_keeps_dispatching_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 11, 9, 0, 5, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return now.astimezone(tz)

    storage = InMemoryStorageBackend()
    scheduler = beat_scheduler.PyWorkflowScheduler(app=Celery(), lazy=True)
    monkeypatch.setattr(beat_scheduler, "datetime", Clock)
    monkeypatch.setattr(scheduler, "_get_storage", lambda: storage)
    dispatched: list[str] = []

    def publish(*, kwargs: dict[str, Any], queue: str) -> None:
        dispatched.append(kwargs["schedule_id"])

    monkeypatch.setattr(execute_scheduled_workflow_task, "apply_async", publish)
    # Stored before specs were validated: an interval of "0s" used to raise
    # ZeroDivisionError on every beat tick.
    for schedule_id, spec, age in [
        ("broken", ScheduleSpec(interval="0s"), 120),
        ("valid", ScheduleSpec(cron="* * * * *"), 60),
    ]:
        await storage.create_schedule(
            _stored(spec, schedule_id=schedule_id, next_run_time=now - timedelta(seconds=age))
        )

    await scheduler._process_due_schedules()
    broken = await storage.get_schedule("broken")
    assert broken is not None
    assert broken.status == ScheduleStatus.PAUSED
    assert broken.next_run_time is None

    now += timedelta(minutes=1)
    await scheduler._process_due_schedules()
    assert dispatched == ["valid", "valid"]


@pytest.mark.asyncio
async def test_trigger_computes_next_run_before_starting_the_workflow(storage) -> None:
    # #553: the workflow used to start first, then next-run computation raised,
    # so nothing was persisted and the schedule fired again on every tick.
    await storage.create_schedule(_stored(ScheduleSpec(interval="0s")))

    with pytest.raises(InvalidScheduleError, match="paused"):
        await trigger_schedule("stored", storage=storage)

    assert RUNS == []
    schedule = await storage.get_schedule("stored")
    assert schedule is not None
    assert schedule.status == ScheduleStatus.PAUSED
    assert schedule.total_runs == 0


@pytest.mark.asyncio
async def test_local_scheduler_does_not_refire_a_broken_schedule(storage) -> None:
    await storage.create_schedule(_stored(ScheduleSpec(interval="0s")))
    scheduler = LocalScheduler(storage=storage)

    await scheduler._tick()
    await scheduler._tick()

    assert RUNS == []
    schedule = await storage.get_schedule("stored")
    assert schedule is not None
    assert schedule.status == ScheduleStatus.PAUSED
    assert not await storage.get_due_schedules(datetime.now(UTC))


@pytest.mark.asyncio
async def test_trigger_persists_stats_and_next_run_for_a_valid_spec(storage) -> None:
    await storage.create_schedule(_stored(ScheduleSpec(interval="5m")))

    await trigger_schedule("stored", storage=storage)

    schedule = await storage.get_schedule("stored")
    assert schedule is not None
    assert RUNS == ["ran"]
    assert schedule.total_runs == 1
    assert schedule.last_run_at is not None
    assert schedule.next_run_time == schedule.last_run_at + timedelta(minutes=5)


@pytest.mark.asyncio
async def test_resume_requires_a_valid_spec(storage) -> None:
    await storage.create_schedule(
        _stored(ScheduleSpec(interval="0s"), status=ScheduleStatus.PAUSED, next_run_time=None)
    )

    with pytest.raises(InvalidScheduleError):
        await resume_schedule("stored", storage=storage)
    schedule = await storage.get_schedule("stored")
    assert schedule is not None
    assert schedule.status == ScheduleStatus.PAUSED

    await update_schedule("stored", spec=ScheduleSpec(interval="5m"), storage=storage)
    resumed = await resume_schedule("stored", storage=storage)
    assert resumed.status == ScheduleStatus.ACTIVE
    assert resumed.next_run_time is not None

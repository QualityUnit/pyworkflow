"""Exercise cron expressions through the same API used by stored schedules."""

from datetime import UTC, datetime
from importlib import import_module
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from pyworkflow.storage.schemas import ScheduleSpec
from pyworkflow.utils.schedule import (
    calculate_backfill_times,
    calculate_next_run_time,
    validate_cron_expression,
)


@pytest.mark.parametrize(
    ("expression", "expected_minute"),
    [
        # Changed: 6.2.4 treated the singleton stepped value as a wildcard step.
        pytest.param("59/15 * * * *", 59, id="changed-was-minute-15"),
        pytest.param("*/15 * * * *", 15, id="unchanged-wildcard"),
        pytest.param("59-59/15 * * * *", 15, id="unchanged-equal-range"),
    ],
)
def test_maximum_start_step_is_distinct_from_wildcard_or_equal_range(
    expression: str, expected_minute: int
) -> None:
    now = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
    spec = ScheduleSpec(cron=expression)

    assert validate_cron_expression(expression)
    assert calculate_next_run_time(spec, now=now) == now.replace(minute=expected_minute)


def test_syntactically_valid_cron_can_have_no_next_run() -> None:
    # Changed: 6.2.4 returned February 1 for this expression.
    expression = "0 0 31/5 2 *"

    # Syntax is valid; create_schedule()/update_schedule() reject it with the full spec.
    assert validate_cron_expression(expression)
    assert (
        calculate_next_run_time(ScheduleSpec(cron=expression), now=datetime(2026, 1, 1, tzinfo=UTC))
        is None
    )


def test_february_schedule_can_match_sunday_without_a_day_31() -> None:
    # Changed: 6.2.4 raised CroniterBadDateError instead of matching Sunday.
    spec = ScheduleSpec(cron="0 0 31 2 0")

    assert calculate_next_run_time(spec, now=datetime(2026, 1, 1, tzinfo=UTC)) == datetime(
        2026, 2, 1, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "suffix",
    [
        pytest.param("", id="unchanged-five-fields"),
        # Changed: 6.2.4 accepted the Sunday alias only in five-field expressions.
        pytest.param(" 0", id="changed-six-fields-was-rejected"),
        pytest.param(" 0 2026", id="changed-seven-fields-was-rejected"),
    ],
)
def test_sunday_alias_is_supported_with_optional_seconds_and_year(
    suffix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(import_module("croniter.croniter"), "time", now.timestamp)
    expression = f"0 0 * * 7{suffix}"

    assert validate_cron_expression(expression)
    assert calculate_next_run_time(ScheduleSpec(cron=expression), now=now) == datetime(
        2026, 1, 4, tzinfo=UTC
    )


@pytest.mark.parametrize(
    "expression",
    [
        # Changed: 6.2.4 accepted these forms and produced a run.
        pytest.param("0 0 0 * * *", id="changed-zero-day-was-day-one"),
        pytest.param(
            "\N{ARABIC-INDIC DIGIT FIVE} * * * *", id="changed-non-ascii-digit-was-minute-five"
        ),
    ],
)
def test_validation_rejects_zero_day_of_month_and_non_ascii_digits(expression: str) -> None:
    assert not validate_cron_expression(expression)
    # A previously persisted string ends its schedule instead of raising on every tick.
    assert (
        calculate_next_run_time(ScheduleSpec(cron=expression), now=datetime(2026, 1, 1, tzinfo=UTC))
        is None
    )


@pytest.mark.parametrize(
    "expression",
    [
        # croniter 7 rejects these separators; PyWorkflow normalizes them so
        # stored expressions keep the meaning they had on croniter 6.
        pytest.param("0\N{NO-BREAK SPACE}0 * * *", id="non-ascii-space-separator"),
        pytest.param("0\x1c0 * * *", id="ascii-control-separator"),
    ],
)
def test_non_ascii_whitespace_separators_are_normalized(expression: str) -> None:
    assert validate_cron_expression(expression)
    assert calculate_next_run_time(
        ScheduleSpec(cron=expression), now=datetime(2026, 1, 1, 12, tzinfo=UTC)
    ) == datetime(2026, 1, 2, tzinfo=UTC)


def test_random_cron_range_must_fit_the_field_even_if_the_draw_would() -> None:
    # Changed: 6.2.4 accepted this range when the randomly chosen value was valid.
    with patch("random.randint", return_value=5):
        assert not validate_cron_expression("R(0-99) * * * *")


@pytest.mark.parametrize(
    "expression", ["H/60 * * * *", "H(0-99) * * * *", "0 0 * * 1#0", "0 0 * * 1#7"]
)
def test_unsupported_cron_remains_invalid(expression: str) -> None:
    # Unchanged under a normal interpreter: there is no hash ID and nth values must be 1..5.
    assert not validate_cron_expression(expression)


def test_backfill_does_not_invent_an_hourly_run_in_a_half_hour_dst_gap() -> None:
    # Changed: 6.2.4 also reported a 02:30 run when the clock advanced from 02:00.
    spec = ScheduleSpec(cron="0 * * * *", timezone="Australia/Lord_Howe")
    tz = ZoneInfo(spec.timezone)
    start = datetime(2026, 10, 4, 1, 3, tzinfo=tz)
    end = datetime(2026, 10, 4, 4, tzinfo=tz)
    expected = datetime(2026, 10, 4, 3, tzinfo=tz)

    assert calculate_next_run_time(spec, now=start) == expected
    assert calculate_backfill_times(spec, start, end) == [expected]


def test_default_mode_does_not_rebase_the_hours_range() -> None:
    # Unchanged: PyWorkflow does not enable croniter's expand_from_start_time.
    spec = ScheduleSpec(cron="* 8-17 * * *", timezone="Europe/Bratislava")
    assert calculate_next_run_time(spec, now=datetime(2026, 1, 1, 7, 7)) == datetime(
        2026, 1, 1, 8, tzinfo=ZoneInfo(spec.timezone)
    )


def test_backfill_keeps_reachable_run_before_explicit_year_exhaustion() -> None:
    # Changed at the PyWorkflow API: 6.2.4 raised when searching for a second match.
    spec = ScheduleSpec(cron="0 0 1 1 * 0 2027")
    start = datetime(2026, 12, 31, tzinfo=UTC)
    end = datetime(2027, 1, 2, tzinfo=UTC)

    assert calculate_backfill_times(spec, start, end) == [datetime(2027, 1, 1, tzinfo=UTC)]


def test_cron_end_at_is_exclusive() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    end_at = datetime(2026, 1, 2, tzinfo=UTC)
    spec = ScheduleSpec(cron="0 0 * * *", end_at=end_at)

    assert calculate_next_run_time(spec, now=now) is None

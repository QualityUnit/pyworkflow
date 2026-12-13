"""
Schedule time calculation utilities.

Handles cron expression parsing, interval calculation, and calendar-based scheduling.
Uses croniter for cron expression parsing.
"""

import random
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from croniter import CroniterBadDateError, CroniterError, croniter
from loguru import logger

from pyworkflow.storage.schemas import CalendarSpec, Schedule, ScheduleSpec, ScheduleStatus
from pyworkflow.utils.duration import parse_duration

# Limits checked when a schedule is created, updated or resumed
# (validate_schedule_spec). Schedules already stored are not re-checked, but a
# spec that can no longer produce a next run pauses its schedule
# (set_next_run_time_or_pause) instead of failing on every scheduler tick.

#: Shortest interval a schedule may use.
MIN_INTERVAL_SECONDS = 10
#: Shortest interval with ``allow_schedule_seconds`` enabled.
MIN_INTERVAL_SECONDS_ALLOW_SECONDS = 1
#: Longest interval or jitter a schedule may use. Keeps run-time date
#: arithmetic far from the limits of datetime.
MAX_SCHEDULE_DURATION_SECONDS = 366 * 86400
#: Most entries a calendar spec may list (each is searched up to a year ahead).
MAX_CALENDAR_ENTRIES = 100
#: Longest cron expression accepted.
MAX_CRON_LENGTH = 256

# Largest day of each month (February counts its leap day).
_MAX_DAY_OF_MONTH = {
    1: 31,
    2: 29,
    3: 31,
    4: 30,
    5: 31,
    6: 30,
    7: 31,
    8: 31,
    9: 30,
    10: 31,
    11: 30,
    12: 31,
}


def calculate_next_run_time(
    spec: ScheduleSpec,
    last_run: datetime | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """
    Calculate the next run time for a schedule.

    Args:
        spec: Schedule specification
        last_run: Last execution time (for interval-based)
        now: Current time (defaults to now in spec's timezone)

    Returns:
        Next run datetime (timezone-aware) or None if schedule has ended

    Examples:
        >>> spec = ScheduleSpec(cron="0 9 * * *")
        >>> next_run = calculate_next_run_time(spec)

        >>> spec = ScheduleSpec(interval="5m")
        >>> next_run = calculate_next_run_time(spec, last_run=datetime.now(UTC))
    """
    tz = ZoneInfo(spec.timezone)

    if now is None:
        now = datetime.now(tz)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=tz)

    # Check if schedule has ended
    if spec.end_at:
        end_at = spec.end_at
        if end_at.tzinfo is None:
            end_at = end_at.replace(tzinfo=tz)
        if now >= end_at:
            return None

    # Check if schedule hasn't started yet
    if spec.start_at:
        start_at = spec.start_at
        if start_at.tzinfo is None:
            start_at = start_at.replace(tzinfo=tz)
        base_time = start_at if now < start_at else now
    else:
        base_time = now

    next_time: datetime | None = None

    if spec.cron:
        next_time = _next_cron_time(spec.cron, base_time, tz)
    elif spec.interval:
        next_time = _next_interval_time(spec.interval, last_run, base_time, tz)
    elif spec.calendar:
        next_time = _next_calendar_time(spec.calendar, base_time, tz)

    if next_time is None:
        return None

    return apply_jitter_and_end_at(spec, next_time)


def apply_jitter_and_end_at(spec: ScheduleSpec, next_time: datetime) -> datetime | None:
    """
    Turn a nominal run time into the stored one: drop it if it falls on or
    after the spec's end_at, otherwise add the spec's jitter (and drop it if
    the jitter pushes it past end_at).

    Returns:
        The run time, or None if the schedule has ended by then.
    """
    end_at: datetime | None = None
    if spec.end_at:
        end_at = spec.end_at
        if end_at.tzinfo is None:
            end_at = end_at.replace(tzinfo=ZoneInfo(spec.timezone))
        if next_time >= end_at:
            return None

    if spec.jitter:
        jitter_seconds = parse_duration(spec.jitter)
        next_time = next_time + timedelta(seconds=random.randint(0, jitter_seconds))
        if end_at is not None and next_time >= end_at:
            return None

    return next_time


def normalize_cron_expression(cron_expr: str) -> str:
    """
    Collapse any run of whitespace (including non-ASCII whitespace such as a
    no-break space) between cron fields into a single ASCII space.

    croniter 7 rejects non-ASCII whitespace that croniter 6 accepted, so
    expressions stored before the upgrade keep their meaning.
    """
    return " ".join(cron_expr.split())


def _next_cron_time(
    cron_expr: str,
    base_time: datetime,
    tz: ZoneInfo,
) -> datetime | None:
    """
    Calculate next cron execution time.

    Args:
        cron_expr: Cron expression (e.g., "0 9 * * *")
        base_time: Base time to calculate from
        tz: Timezone

    Returns:
        Next cron execution time, or None if the expression has no further
        match (e.g. "0 0 31 2 *", or a year field in the past) or can no
        longer be parsed. Returning None ends the schedule instead of letting
        a stored schedule fail, and re-fire, on every scheduler tick.
    """
    if base_time.tzinfo is None:
        base_time = base_time.replace(tzinfo=tz)

    try:
        cron = croniter(normalize_cron_expression(cron_expr), base_time)
        return cron.get_next(datetime)
    except CroniterBadDateError:
        # No future match. croniter >= 7 raises here for expressions that
        # croniter 6 mis-expanded (e.g. "31/5" in the day field).
        return None
    except (CroniterError, ValueError, KeyError) as e:
        # Stored before a croniter upgrade made it invalid.
        logger.warning(
            "Cron expression can no longer be parsed; schedule has no next run",
            cron=cron_expr,
            error=str(e),
        )
        return None


def _next_interval_time(
    interval: str,
    last_run: datetime | None,
    base_time: datetime,
    tz: ZoneInfo,
) -> datetime:
    """
    Calculate next interval execution time.

    Args:
        interval: Interval string (e.g., "5m", "1h")
        last_run: Last run time
        base_time: Current time
        tz: Timezone

    Returns:
        Next interval execution time
    """
    interval_seconds = parse_duration(interval)
    if interval_seconds <= 0:
        raise ValueError(f"Schedule interval must be positive: {interval!r}")

    if last_run is None:
        # First run - start immediately (at base_time)
        return base_time

    if last_run.tzinfo is None:
        last_run = last_run.replace(tzinfo=tz)

    next_time = last_run + timedelta(seconds=interval_seconds)

    if next_time < base_time:
        # Catch up - calculate how many intervals have passed
        elapsed = (base_time - last_run).total_seconds()
        intervals_passed = int(elapsed / interval_seconds)
        next_time = last_run + timedelta(seconds=interval_seconds * (intervals_passed + 1))

    return next_time


def _next_calendar_time(
    calendars: list[CalendarSpec],
    base_time: datetime,
    tz: ZoneInfo,
) -> datetime | None:
    """
    Calculate next calendar execution time.

    Args:
        calendars: List of calendar specifications
        base_time: Base time to calculate from
        tz: Timezone

    Returns:
        Next matching calendar time, or None if no match found
    """
    candidates: list[datetime] = []

    for cal in calendars:
        next_time = _next_calendar_match(cal, base_time, tz)
        if next_time:
            candidates.append(next_time)

    return min(candidates) if candidates else None


def _next_calendar_match(
    cal: CalendarSpec,
    base_time: datetime,
    tz: ZoneInfo,
) -> datetime | None:
    """
    Find next datetime matching a CalendarSpec.

    This function searches forward from base_time to find the next
    datetime that matches all specified constraints in the CalendarSpec.

    Args:
        cal: Calendar specification
        base_time: Base time to start searching from
        tz: Timezone

    Returns:
        Next matching datetime, or None if no match in next year
    """
    if base_time.tzinfo is None:
        base_time = base_time.replace(tzinfo=tz)

    # Start from the next second after base_time
    current = base_time + timedelta(seconds=1)

    # Set to the specified time
    current = current.replace(
        hour=cal.hour,
        minute=cal.minute,
        second=cal.second,
        microsecond=0,
    )

    # If this time has passed today, move to tomorrow
    if current <= base_time:
        current = current + timedelta(days=1)

    # Search up to 366 days ahead (one full year + leap day)
    max_iterations = 366
    for _ in range(max_iterations):
        matches = True

        # Check month constraint
        if cal.month is not None and current.month != cal.month:
            matches = False

        # Check day_of_month constraint
        if cal.day_of_month is not None and current.day != cal.day_of_month:
            matches = False

        # Check day_of_week constraint (0=Monday, 6=Sunday)
        if cal.day_of_week is not None and current.weekday() != cal.day_of_week:
            matches = False

        if matches:
            return current

        # Move to next day
        current = current + timedelta(days=1)
        current = current.replace(
            hour=cal.hour,
            minute=cal.minute,
            second=cal.second,
            microsecond=0,
        )

    # No match found within the search window
    return None


def calculate_backfill_times(
    spec: ScheduleSpec,
    start_time: datetime,
    end_time: datetime,
) -> list[datetime]:
    """
    Calculate all scheduled times in a time range for backfill.

    This is used to create runs for times that were missed
    (e.g., due to scheduler downtime).

    Args:
        spec: Schedule specification
        start_time: Start of backfill range
        end_time: End of backfill range

    Returns:
        List of scheduled execution times in chronological order

    Examples:
        >>> spec = ScheduleSpec(cron="0 * * * *")  # Every hour
        >>> times = calculate_backfill_times(
        ...     spec,
        ...     datetime(2024, 1, 1, 0, 0),
        ...     datetime(2024, 1, 1, 3, 0),
        ... )
        >>> len(times)  # 0:00, 1:00, 2:00 (3:00 is end, not included)
        3
    """
    times: list[datetime] = []

    # Use start_time as the reference point
    current = start_time

    # Disable jitter for backfill to get consistent times
    spec_no_jitter = ScheduleSpec(
        cron=spec.cron,
        interval=spec.interval,
        calendar=spec.calendar,
        timezone=spec.timezone,
        start_at=spec.start_at,
        end_at=spec.end_at,
        jitter=None,  # No jitter for backfill
    )

    # For interval-based, we need the last run before start_time
    last_run = None
    if spec.interval:
        # Calculate what the last run would have been before start_time
        interval_seconds = parse_duration(spec.interval)
        if interval_seconds <= 0:
            raise ValueError(f"Schedule interval must be positive: {spec.interval!r}")
        if spec.start_at and spec.start_at < start_time:
            # Calculate intervals since start_at
            elapsed = (start_time - spec.start_at).total_seconds()
            intervals = int(elapsed / interval_seconds)
            last_run = spec.start_at + timedelta(seconds=intervals * interval_seconds)
        else:
            last_run = start_time

    max_iterations = 10000  # Safety limit
    iteration = 0

    while iteration < max_iterations:
        next_time = calculate_next_run_time(spec_no_jitter, last_run, current)

        if next_time is None:
            break

        if next_time >= end_time:
            break

        times.append(next_time)

        # Move past this time
        current = next_time + timedelta(seconds=1)
        last_run = next_time
        iteration += 1

    return times


def validate_cron_expression(cron_expr: str, *, allow_seconds: bool = False) -> bool:
    """
    Validate a cron expression.

    Args:
        cron_expr: Cron expression to validate
        allow_seconds: Accept a seconds field (the optional sixth field) that
            matches more than one second of the minute, e.g. "* * * * * *".
            Without it, a seconds field must be a single number, so the
            expression fires at most once a minute like a standard
            five-field cron.

    This checks syntax only. Whether the expression still has a future run
    depends on the schedule's timezone and start time; create_schedule() and
    update_schedule() check that with the full spec.

    Returns:
        True if valid, False otherwise

    Examples:
        >>> validate_cron_expression("0 9 * * *")
        True
        >>> validate_cron_expression("invalid")
        False
        >>> validate_cron_expression("* * * * * *")
        False
        >>> validate_cron_expression("* * * * * *", allow_seconds=True)
        True
    """
    if not isinstance(cron_expr, str) or len(cron_expr) > MAX_CRON_LENGTH:
        return False
    normalized = normalize_cron_expression(cron_expr)
    if not normalized.isascii():
        return False
    if not allow_seconds and not _seconds_field_is_single_value(normalized):
        return False
    try:
        croniter(normalized)
        return True
    except (CroniterError, ValueError, KeyError):
        return False


def _seconds_field_is_single_value(normalized_cron: str) -> bool:
    """True unless the cron has a seconds field matching more than one second."""
    fields = normalized_cron.split(" ")
    if len(fields) < 6:
        return True
    # croniter reads a sixth field as seconds (and a seventh as the year).
    return re.fullmatch(r"[0-9]{1,2}", fields[5]) is not None


def validate_schedule_spec(spec: ScheduleSpec, *, allow_seconds: bool = False) -> None:
    """
    Check a schedule spec against the limits a new or changed schedule must meet.

    - It has a cron, interval or calendar.
    - The timezone is a known IANA name.
    - The cron parses, uses ASCII only, is at most MAX_CRON_LENGTH long, and
      fires at most once a minute (see validate_cron_expression).
    - The interval is between MIN_INTERVAL_SECONDS and
      MAX_SCHEDULE_DURATION_SECONDS; the jitter at most the latter.
    - The calendar has at most MAX_CALENDAR_ENTRIES entries, each with fields
      in range and a day of month that its month can have.

    Args:
        spec: Schedule specification
        allow_seconds: Accept cron seconds fields and intervals down to
            MIN_INTERVAL_SECONDS_ALLOW_SECONDS (``allow_schedule_seconds``
            in the PyWorkflow config).

    Raises:
        InvalidScheduleError: The spec breaks one of these limits.
    """
    from pyworkflow.core.exceptions import InvalidScheduleError

    if not spec.cron and not spec.interval and not spec.calendar:
        raise InvalidScheduleError("Schedule spec must have cron, interval, or calendar")

    try:
        if not isinstance(spec.timezone, str):
            raise TypeError("timezone must be a string")
        ZoneInfo(spec.timezone)
    except Exception as e:
        raise InvalidScheduleError(f"Invalid schedule timezone: {spec.timezone!r}") from e

    if spec.cron:
        _validate_cron_spec(spec.cron, allow_seconds=allow_seconds)

    if spec.interval:
        minimum = MIN_INTERVAL_SECONDS_ALLOW_SECONDS if allow_seconds else MIN_INTERVAL_SECONDS
        seconds = _schedule_duration_seconds(spec.interval, "interval")
        if seconds < minimum:
            hint = "" if allow_seconds else " (allow_schedule_seconds lowers it to 1s)"
            raise InvalidScheduleError(
                f"Schedule interval {spec.interval!r} is shorter than the minimum of "
                f"{minimum}s{hint}"
            )

    if spec.jitter:
        _schedule_duration_seconds(spec.jitter, "jitter")

    if spec.calendar:
        _validate_calendar(spec.calendar)


def _validate_cron_spec(cron: Any, *, allow_seconds: bool) -> None:
    from pyworkflow.core.exceptions import InvalidScheduleError

    if not isinstance(cron, str):
        raise InvalidScheduleError("Cron expression must be a string")
    if len(cron) > MAX_CRON_LENGTH:
        raise InvalidScheduleError(f"Cron expression is longer than {MAX_CRON_LENGTH} characters")
    if validate_cron_expression(cron, allow_seconds=allow_seconds):
        return
    if not allow_seconds and validate_cron_expression(cron, allow_seconds=True):
        raise InvalidScheduleError(
            f"Cron expression fires more than once a minute: {cron}. Its seconds field "
            "must be a single number unless allow_schedule_seconds is enabled"
        )
    raise InvalidScheduleError(f"Invalid cron expression: {cron}")


def _schedule_duration_seconds(value: Any, name: str) -> int:
    """Parse an interval or jitter, enforcing ASCII digits and the maximum."""
    from pyworkflow.core.exceptions import InvalidScheduleError

    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise InvalidScheduleError(f"Schedule {name} must be a duration string like '5m'")
    try:
        seconds = parse_duration(value)
    except ValueError as e:
        raise InvalidScheduleError(f"Invalid schedule {name}: {value!r}") from e
    if seconds < 0 or seconds > MAX_SCHEDULE_DURATION_SECONDS:
        raise InvalidScheduleError(
            f"Schedule {name} {value!r} is outside 0s..{MAX_SCHEDULE_DURATION_SECONDS // 86400}d"
        )
    return seconds


def _validate_calendar(calendar: Any) -> None:
    from pyworkflow.core.exceptions import InvalidScheduleError

    if not isinstance(calendar, list):
        raise InvalidScheduleError("Schedule calendar must be a list of CalendarSpec")
    if len(calendar) > MAX_CALENDAR_ENTRIES:
        raise InvalidScheduleError(
            f"Schedule calendar has more than {MAX_CALENDAR_ENTRIES} entries"
        )

    def field(entry: CalendarSpec, name: str, low: int, high: int, optional: bool) -> int | None:
        value = getattr(entry, name)
        if value is None and optional:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise InvalidScheduleError(
                f"Calendar {name} must be an integer from {low} to {high}, got {value!r}"
            )
        return value

    for entry in calendar:
        if not isinstance(entry, CalendarSpec):
            raise InvalidScheduleError("Schedule calendar entries must be CalendarSpec")
        field(entry, "second", 0, 59, optional=False)
        field(entry, "minute", 0, 59, optional=False)
        field(entry, "hour", 0, 23, optional=False)
        day = field(entry, "day_of_month", 1, 31, optional=True)
        month = field(entry, "month", 1, 12, optional=True)
        field(entry, "day_of_week", 0, 6, optional=True)
        if day is not None and month is not None and day > _MAX_DAY_OF_MONTH[month]:
            raise InvalidScheduleError(f"Calendar day {day} never occurs in month {month}")


def set_next_run_time_or_pause(
    schedule: Schedule,
    *,
    last_run: datetime | None,
    now: datetime | None = None,
) -> bool:
    """
    Set a stored schedule's next_run_time from its spec, without raising.

    A spec stored before create_schedule()/update_schedule() checked it (an
    interval of "0s", a jitter too large for date arithmetic, a calendar field
    out of range) can make calculate_next_run_time() raise. Left alone, such a
    schedule stays due and fails on every scheduler tick. Instead it is paused
    with no next run, and the error is logged. Updating its spec and resuming
    it re-enables it. The caller persists the schedule.

    Returns:
        True if next_run_time was set (None when the schedule has ended),
        False if the schedule was paused.
    """
    try:
        schedule.next_run_time = calculate_next_run_time(schedule.spec, last_run=last_run, now=now)
        return True
    except Exception as e:
        logger.error(
            "Pausing schedule: its spec cannot produce a next run time. "
            "Update the schedule's spec, then resume it.",
            schedule_id=schedule.schedule_id,
            workflow_name=schedule.workflow_name,
            error_type=type(e).__name__,
            error=str(e),
        )
        schedule.status = ScheduleStatus.PAUSED
        schedule.next_run_time = None
        schedule.updated_at = datetime.now(UTC)
        return False


def describe_schedule(spec: ScheduleSpec) -> str:
    """
    Generate a human-readable description of a schedule.

    Args:
        spec: Schedule specification

    Returns:
        Human-readable description

    Examples:
        >>> spec = ScheduleSpec(cron="0 9 * * *")
        >>> describe_schedule(spec)
        'Cron: 0 9 * * * (UTC)'

        >>> spec = ScheduleSpec(interval="5m")
        >>> describe_schedule(spec)
        'Every 5m (UTC)'
    """
    tz_str = f" ({spec.timezone})"

    if spec.cron:
        return f"Cron: {spec.cron}{tz_str}"
    elif spec.interval:
        return f"Every {spec.interval}{tz_str}"
    elif spec.calendar:
        parts = []
        for cal in spec.calendar:
            part = f"{cal.hour:02d}:{cal.minute:02d}:{cal.second:02d}"
            if cal.day_of_week is not None:
                days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
                part = f"{days[cal.day_of_week]} at {part}"
            elif cal.day_of_month is not None:
                part = f"Day {cal.day_of_month} at {part}"
            parts.append(part)
        return f"Calendar: {', '.join(parts)}{tz_str}"
    else:
        return "No schedule defined"

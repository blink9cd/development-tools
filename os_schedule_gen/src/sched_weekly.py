"""The weekly instant, held once, and every notation a scheduler wants derived from it.

Private to os_schedule_gen: consumers reach it through the re-export in
``os_schedule_gen.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from typing import Dict, List, Optional, Sequence, Tuple, Union

from sched_daily import (
    DailySchedule,
    HourlySchedule,
    IntervalSchedule,
    refuse_bad_clock,
)

#: The weekday names, in the order Task Scheduler spells them. Public because the
#: caller's ``--day`` bounds itself to this tuple with argparse ``choices``, and a
#: second hand-typed list is how that CLI starts accepting a day no backend renders.
DAYS = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)
# systemd's OnCalendar day tokens, indexed to match DAYS (Monday first). Fixed ASCII
# abbreviations rather than a strftime("%a") render, which would follow LC_TIME and could
# emit a localized token systemd does not parse.
_SYSTEMD_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class WeeklySchedule:
    """One weekly instant, and the one representation every backend derives from.

    Four schedulers spell the same instant four different ways: Task Scheduler wants an
    English day element and an ISO ``StartBoundary``, systemd an abbreviated day name,
    launchd and cron an integer, and those integers count Sunday as 0 where ISO
    weekdays count Monday as 1. Holding the instant once and deriving each notation from
    it is what stops the four from drifting apart; four hand-maintained copies is exactly
    the defect this type exists to prevent, which is why the Windows form derives from it
    too rather than remaining the independent original it started as.
    """

    weekday: str  # a DAYS member, and also Task Scheduler's own English day name
    hour: int
    minute: int

    def __post_init__(self) -> None:
        """Refuse a field no backend renders: the XML uses *weekday* as an element name."""
        if self.weekday not in DAYS:
            raise ValueError(
                f"weekday must be one of {', '.join(DAYS)}: {self.weekday!r}"
            )
        refuse_bad_clock(self.hour, self.minute)

    @property
    def _day_index(self) -> int:
        """Monday-zero index of *weekday*: the pivot every other form is derived from."""
        return DAYS.index(self.weekday)

    @property
    def _sunday_zero_day(self) -> int:
        """Day index counting Sunday as 0, the convention launchd and cron share.

        Named once because two backends use it. Deriving cron's field from launchd's
        would read as a coincidence between unrelated schedulers, while writing the
        arithmetic twice would let a fix to one silently drift from the other.
        """
        return (self._day_index + 1) % 7

    @property
    def hhmm(self) -> str:
        """Zero-padded 24-hour ``HH:MM`` (Windows ``StartBoundary``, systemd time)."""
        return f"{self.hour:02d}:{self.minute:02d}"

    @property
    def xml_day_element(self) -> str:
        """Task Scheduler's ``<DaysOfWeek>`` child element."""
        return f"<{self.weekday} />"

    @property
    def systemd_day(self) -> str:
        """The abbreviated day token systemd's ``OnCalendar=`` accepts."""
        return _SYSTEMD_DAYS[self._day_index]

    @property
    def systemd_on_calendar(self) -> str:
        """The whole ``OnCalendar=`` value."""
        return f"{self.systemd_day} {self.hhmm}"

    @property
    def launchd_weekday(self) -> int:
        """The ``StartCalendarInterval.Weekday`` launchd wants (Sunday 0 .. Saturday 6)."""
        return self._sunday_zero_day

    @property
    def cron_day_of_week(self) -> int:
        """The day-of-week field cron wants (Sunday 0 .. Saturday 6)."""
        return self._sunday_zero_day

    @property
    def cron_fields(self) -> str:
        """The five cron time fields: ``minute hour * * day-of-week``.

        Plain integers, deliberately not zero-padded like :attr:`hhmm`: cron reads
        these as numbers and a leading zero buys nothing.
        """
        return f"{self.minute} {self.hour} * * {self.cron_day_of_week}"


@dataclass(frozen=True)
class MultiDaySchedule:
    """One clock time firing on one or more unique weekdays in ``DAYS``."""

    weekdays: Tuple[str, ...]
    hour: int
    minute: int

    def __post_init__(self) -> None:
        """Refuse empty, unknown, or duplicate weekdays, or an invalid clock time."""
        if not self.weekdays:
            raise ValueError("weekdays must not be empty")
        seen = set()
        for day in self.weekdays:
            if day not in DAYS:
                raise ValueError(f"weekday must be one of {', '.join(DAYS)}: {day!r}")
            if day in seen:
                raise ValueError(f"duplicate weekday: {day!r}")
            seen.add(day)
        refuse_bad_clock(self.hour, self.minute)

    @property
    def hhmm(self) -> str:
        """Zero-padded 24-hour ``HH:MM``."""
        return f"{self.hour:02d}:{self.minute:02d}"

    @property
    def xml_day_element(self) -> str:
        """Task Scheduler's ``<DaysOfWeek>`` child elements."""
        return "".join(f"<{day} />" for day in self.weekdays)

    @property
    def systemd_on_calendar(self) -> str:
        """The ``OnCalendar=`` value with comma-separated day abbreviations."""
        tokens = ",".join(_SYSTEMD_DAYS[DAYS.index(day)] for day in self.weekdays)
        return f"{tokens} {self.hhmm}"

    @property
    def _sunday_zero_days(self) -> List[int]:
        """Sorted Sunday-zero weekday integers (0..6) for cron and launchd."""
        return sorted((DAYS.index(day) + 1) % 7 for day in self.weekdays)

    @property
    def cron_fields(self) -> str:
        """Five cron fields with comma-separated Sunday-zero day numbers."""
        days = ",".join(str(day) for day in self._sunday_zero_days)
        return f"{self.minute} {self.hour} * * {days}"

    @property
    def launchd_intervals(self) -> List[Dict[str, int]]:
        """List of ``StartCalendarInterval`` dictionaries for launchd."""
        return [
            {
                "Weekday": (DAYS.index(day) + 1) % 7,
                "Hour": self.hour,
                "Minute": self.minute,
            }
            for day in self.weekdays
        ]


def parse_schedule(day: str, time_hhmm: str) -> "WeeklySchedule | None":
    """The schedule from the CLI's ``--day``/``--time``; None when *time_hhmm* is invalid.

    The single validation point for the pair, for every backend. None rather than a
    raised exception because the caller turns it into an exit-2 message naming
    ``--time`` before any host call fires; *day* needs no validation here because
    argparse already bounds it to :data:`DAYS` with ``choices``.
    """
    try:
        parsed = datetime.strptime(time_hhmm, "%H:%M")
    except ValueError:
        return None
    return WeeklySchedule(weekday=day, hour=parsed.hour, minute=parsed.minute)


Schedule = Union[
    WeeklySchedule, MultiDaySchedule, DailySchedule, HourlySchedule, IntervalSchedule
]


def resolve_cli_schedule(
    time: Optional[DailySchedule],
    days: Optional[Sequence[str]],
    every_hour: bool,
    every_minutes: Optional[int],
) -> "Union[Schedule, str]":
    """Validate and build the schedule from CLI options, or return a refusal message."""
    if every_minutes is not None:
        if every_hour or days or time is not None:
            return (
                "--every-minutes cannot be combined with --time, --day, or --every-hour"
            )
        return IntervalSchedule(every_minutes)
    if every_hour:
        if days:
            return "--every-hour cannot be combined with --day"
        return HourlySchedule(time.minute if time is not None else 0)
    if time is None:
        return "--time is required unless --every-hour or --every-minutes is given"
    if not days:
        return time
    ordered = tuple(day for day in DAYS if day in days)
    if len(ordered) == 1:
        return WeeklySchedule(ordered[0], time.hour, time.minute)
    return MultiDaySchedule(ordered, time.hour, time.minute)


def launchd_interval(
    schedule: "Union[WeeklySchedule, MultiDaySchedule, DailySchedule, HourlySchedule]",
    every_hour: bool,
) -> "Union[Dict[str, int], List[Dict[str, int]]]":
    """The ``StartCalendarInterval`` of *schedule*.

    No ``Weekday`` for a daily one, only the minute for hourly, and a list of dicts
    for :class:`MultiDaySchedule`.
    """
    if every_hour or isinstance(schedule, HourlySchedule):
        return {"Minute": schedule.minute}
    if isinstance(schedule, MultiDaySchedule):
        return schedule.launchd_intervals
    interval = {"Hour": schedule.hour, "Minute": schedule.minute}
    if isinstance(schedule, WeeklySchedule):
        interval = {"Weekday": schedule.launchd_weekday, **interval}
    return interval

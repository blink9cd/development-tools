"""The general Task Scheduler XML renderer, and the trigger types it renders.

Private to os_schedule_gen: consumers reach it through the re-export in
``os_schedule_gen.py``.

One template serves every Windows caller. The sweep's weekly task is one call to it (see
``build_task_xml``); a caller that runs every few minutes and also at sign-in is another,
with a different trigger list and logon type. Holding the ``Settings`` block once is the
point: its catch-up and no-overlap rules are policy, and two templates would let a fix land
in one and not the other.

The trigger union is a ``typing.Union`` rather than a runtime ``X | Y``, which between
classes needs 3.10, so this file still imports on 3.9.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PureWindowsPath
import re
from typing import TYPE_CHECKING, Optional, Tuple, Union
from xml.sax.saxutils import escape

from sched_escape import refuse_xml_controls

if TYPE_CHECKING:
    # Type-only: the renderer reads only the schedules' derived notations, so it needs
    # neither class at run time.
    from sched_daily import DailySchedule, HourlySchedule, IntervalSchedule
    from sched_weekly import MultiDaySchedule, WeeklySchedule

#: The principal logon types a caller may request. S4U runs whether or not the user is
#: signed in, with no stored password; InteractiveToken runs only inside the user's own
#: signed-in session, which is what a job needing that session's credentials wants.
LOGON_TYPES = ("S4U", "InteractiveToken")
# Task Scheduler's repetition interval bounds, in minutes: at least one minute, and at
# most one day, past which a daily trigger is the right tool instead.
_MIN_REPEAT_MINUTES = 1
_MAX_REPEAT_MINUTES = 1440
# Task Scheduler's Priority range: 0 is realtime, 10 idle; 7 (below normal) is its own
# default and what every task rendered here carried before the keyword existed.
_MIN_PRIORITY = 0
_MAX_PRIORITY = 10
DEFAULT_PRIORITY = 7
# The schema's restartType bounds: Interval is PT1M..P31D (44640 minutes), and Count is
# an xs:unsignedByte of at least 1.
_MIN_RESTART_MINUTES = 1
_MAX_RESTART_MINUTES = 31 * 24 * 60
_MIN_RESTART_COUNT = 1
_MAX_RESTART_COUNT = 255
#: Valid ISO 8601 duration for Task Scheduler ``<ExecutionTimeLimit>`` (at least one field).
_ISO8601_DURATION = re.compile(
    r"^P(?:(?=\d|T)(?:\d+Y)?(?:\d+M)?(?:\d+D)?(?:T(?=\d)(?:\d+H)?(?:\d+M)?(?:\d+S)?)?)$"
)
#: Task Scheduler environment-variable reference pattern (``%NAME%``).
_TASK_PERCENT_REF = re.compile(r"%[^%]+%")
#: Characters cmd.exe interprets as quote toggles or shell metacharacters.
_CMD_UNSAFE_CHARS = re.compile(r'["&|><^%]')


def is_cmd_target(program: str) -> bool:
    """True when *program* resolves to ``cmd``/``cmd.exe``, ``%COMSPEC%``, or ``.bat``/``.cmd``."""
    normalized = PureWindowsPath(program).name.split(":", 1)[0].rstrip(" .").lower()
    return normalized in ("cmd", "cmd.exe", "%comspec%") or normalized.endswith(
        (".bat", ".cmd")
    )


def refuse_cmd_injection(
    program: str, script: Optional[str], args: Tuple[str, ...]
) -> None:
    """Refuse quotes or shell metacharacters in arguments for ``cmd.exe``/``.bat``/``.cmd``."""
    if not is_cmd_target(program):
        return
    if script is not None and _CMD_UNSAFE_CHARS.search(script) is not None:
        raise ValueError(
            "script contains cmd.exe quotes or metacharacters, which cannot be "
            f"safely passed to {program!r}: {script!r}"
        )
    for index, word in enumerate(args):
        if _CMD_UNSAFE_CHARS.search(word) is not None:
            raise ValueError(
                f"args[{index}] contains cmd.exe quotes or metacharacters, which "
                f"cannot be safely passed to {program!r}: {word!r}"
            )


def task_xml_warnings(
    program: str, args: Sequence[str], working_directory: Optional[str]
) -> "list[str]":
    """Return Task Scheduler hazard warnings for ``cmd.exe``/``.bat``/``.cmd`` and ``%NAME%``."""
    warnings: "list[str]" = []
    if is_cmd_target(program):
        warnings.append(
            "warning: --program targets cmd.exe or a .bat/.cmd script; cmd.exe does not "
            "parse CommandLineToArgvW quoting (delimiters like '=', ',', ';' split words)"
        )
    flagged = [
        opt
        for opt, val in [
            ("--program", program),
            ("--working-directory", working_directory),
            *(("--arg", word) for word in args),
        ]
        if val is not None and _TASK_PERCENT_REF.search(val) is not None
    ]
    if flagged:
        opts = ", ".join(dict.fromkeys(flagged))
        warnings.append(
            f"warning: task-xml {opts} contains a %NAME% pattern; "
            "Task Scheduler expands environment references with no escape"
        )
    return warnings


@dataclass(frozen=True)
class RestartPolicy:
    """Retry a task that could not start every *interval_minutes*, at most *count* times.

    Task Scheduler does not restart a program that started and then failed or was ended.

    *interval_minutes* must lie in 1..44640 and *count* in 1..255, the schema's
    ``restartType`` bounds; ``render_task_xml`` refuses otherwise.
    """

    interval_minutes: int
    count: int


@dataclass(frozen=True)
class WeeklyAt:
    """A ``CalendarTrigger`` firing weekly on *schedule*, not before *start_date*."""

    schedule: Union[WeeklySchedule, MultiDaySchedule]
    start_date: date


@dataclass(frozen=True)
class DailyAt:
    """A ``CalendarTrigger`` firing every day at *schedule*, not before *start_date*."""

    schedule: DailySchedule
    start_date: date


@dataclass(frozen=True)
class RepeatEvery:
    """A ``TimeTrigger`` from *start* (naive local time), repeating every *minutes*.

    Its ``Repetition`` carries no ``Duration``, which Task Scheduler reads as "repeat
    indefinitely". *minutes* must lie in 1..1440; ``render_task_xml`` refuses otherwise.
    """

    minutes: int
    start: datetime


@dataclass(frozen=True)
class AtLogon:
    r"""A ``LogonTrigger`` for one user, given as ``DOMAIN\user`` by the caller at run time."""

    user_id: str


TaskTrigger = Union[WeeklyAt, DailyAt, RepeatEvery, AtLogon]


def trigger_for_schedule(
    schedule: "Union[WeeklySchedule, MultiDaySchedule, DailySchedule, HourlySchedule, IntervalSchedule]",
    start_date: date,
) -> TaskTrigger:
    """Map any library schedule to its corresponding Task Scheduler trigger."""
    from sched_daily import DailySchedule, HourlySchedule, IntervalSchedule

    if isinstance(schedule, DailySchedule):
        return DailyAt(schedule, start_date)
    if isinstance(schedule, HourlySchedule):
        return RepeatEvery(
            60,
            datetime(
                start_date.year, start_date.month, start_date.day, 0, schedule.minute
            ),
        )
    if isinstance(schedule, IntervalSchedule):
        return RepeatEvery(
            schedule.minutes,
            datetime(start_date.year, start_date.month, start_date.day, 0, 0),
        )
    return WeeklyAt(schedule, start_date)


def _validate(triggers: Sequence[TaskTrigger], logon_type: str) -> None:
    """Raise ValueError for input Task Scheduler would reject or silently misread."""
    if not triggers:
        raise ValueError("a task needs at least one trigger")
    if logon_type not in LOGON_TYPES:
        raise ValueError(f"logon_type must be one of {LOGON_TYPES}, not {logon_type!r}")
    for trigger in triggers:
        if isinstance(trigger, RepeatEvery) and (
            type(trigger.minutes) is not int
            or not (_MIN_REPEAT_MINUTES <= trigger.minutes <= _MAX_REPEAT_MINUTES)
        ):
            raise ValueError(
                f"repeat minutes must be {_MIN_REPEAT_MINUTES}..{_MAX_REPEAT_MINUTES}, "
                f"not {trigger.minutes!r}"
            )
        if isinstance(trigger, AtLogon):
            if not trigger.user_id.strip():
                raise ValueError(f"user_id must be non-blank: {trigger.user_id!r}")
            refuse_xml_controls(user_id=trigger.user_id)


def _refuse_out_of_range(name: str, value: object, low: int, high: int) -> None:
    """Raise ValueError unless *value* is a true int (not a bool) in *low*..*high*."""
    if type(value) is not int or not (low <= value <= high):
        raise ValueError(f"{name} must be an int in {low}..{high}, not {value!r}")


def _validate_settings(priority: int, restart: "RestartPolicy | None") -> None:
    """Raise ValueError for a priority or restart policy the schema would reject."""
    _refuse_out_of_range("priority", priority, _MIN_PRIORITY, _MAX_PRIORITY)
    if restart is not None:
        _refuse_out_of_range(
            "restart interval_minutes",
            restart.interval_minutes,
            _MIN_RESTART_MINUTES,
            _MAX_RESTART_MINUTES,
        )
        _refuse_out_of_range(
            "restart count", restart.count, _MIN_RESTART_COUNT, _MAX_RESTART_COUNT
        )


def _restart_xml(restart: "RestartPolicy | None") -> str:
    """The ``RestartOnFailure`` element with its own leading newline, or "" for None.

    It renders after ``Priority``, at the end of ``Settings``. The schema's
    ``settingsType`` is an ``xs:all`` group, so its children may appear in any order;
    appending keeps the existing elements, and so the default output, unchanged.
    """
    if restart is None:
        return ""
    return f"""
    <RestartOnFailure>
      <Interval>PT{restart.interval_minutes}M</Interval>
      <Count>{restart.count}</Count>
    </RestartOnFailure>"""


def _trigger_xml(trigger: TaskTrigger) -> str:
    """One trigger element, indented to sit inside ``<Triggers>``."""
    if isinstance(trigger, WeeklyAt):
        start = f"{trigger.start_date.isoformat()}T{trigger.schedule.hhmm}:00"
        return f"""    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByWeek>
        <DaysOfWeek>{trigger.schedule.xml_day_element}</DaysOfWeek>
        <WeeksInterval>1</WeeksInterval>
      </ScheduleByWeek>
    </CalendarTrigger>"""
    if isinstance(trigger, DailyAt):
        start = f"{trigger.start_date.isoformat()}T{trigger.schedule.hhmm}:00"
        return f"""    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>"""
    if isinstance(trigger, RepeatEvery):
        start = trigger.start.isoformat(timespec="seconds")
        return f"""    <TimeTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT{trigger.minutes}M</Interval>
      </Repetition>
    </TimeTrigger>"""
    return f"""    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(trigger.user_id)}</UserId>
    </LogonTrigger>"""


def render_task_xml(
    *,
    task_name: str,
    description: str,
    triggers: Sequence[TaskTrigger],
    logon_type: str,
    command: str,
    arguments: str,
    working_directory: "str | None",
    execution_limit: str,
    priority: int = DEFAULT_PRIORITY,
    restart_on_failure: "RestartPolicy | None" = None,
) -> str:
    """Render a Task Scheduler (schema 1.4) task, least privilege, as an XML string.

    *command* is an absolute executable; *arguments* an already-quoted Windows command
    line, XML-escaped here with ``"`` as ``&quot;``; *execution_limit* an ISO 8601
    duration such as ``PT10M``. A *working_directory* of None omits the element, which
    Task Scheduler reads as its own default; an empty *arguments* omits that element too.
    Triggers render in the order given. *priority* is the process priority class, 0
    (highest) to 10, defaulting to Task Scheduler's own 7; *restart_on_failure*, when
    given, renders a ``RestartOnFailure`` policy, and None (the default) renders none.
    Raises ValueError for no triggers, an unknown *logon_type*, a repeat interval
    outside 1..1440, a priority outside 0..10, or a restart policy outside its bounds.
    """
    _validate(triggers, logon_type)
    _validate_settings(priority, restart_on_failure)
    refuse_xml_controls(
        task_name=task_name,
        description=description,
        command=command,
        arguments=arguments,
        working_directory=working_directory,
        execution_limit=execution_limit,
    )
    if _ISO8601_DURATION.fullmatch(execution_limit) is None:
        raise ValueError(
            f"execution_limit must be an ISO 8601 duration, not {execution_limit!r}"
        )
    trigger_block = "\n".join(_trigger_xml(trigger) for trigger in triggers)
    args = escape(arguments, {'"': "&quot;"})
    # Each optional element carries its own leading newline and indent, so leaving one
    # out leaves no blank line behind.
    args_line = f"\n      <Arguments>{args}</Arguments>" if arguments else ""
    work_line = (
        f"\n      <WorkingDirectory>{escape(working_directory)}</WorkingDirectory>"
        if working_directory is not None
        else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{escape(description)}</Description>
    <URI>{escape(task_name)}</URI>
  </RegistrationInfo>
  <Triggers>
{trigger_block}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>{logon_type}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>{escape(execution_limit)}</ExecutionTimeLimit>
    <Priority>{priority}</Priority>{_restart_xml(restart_on_failure)}
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(command)}</Command>{args_line}{work_line}
    </Exec>
  </Actions>
</Task>"""

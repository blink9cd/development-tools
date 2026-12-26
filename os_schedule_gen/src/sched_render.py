"""Target renderers and stdout writer for the os_schedule_gen CLI.

Private to os_schedule_gen: called by ``sched_cli`` to render each requested
scheduler target into ``(filename, bytes)`` pairs or print them to stdout.

Entry point assumptions: stays at the Python 3.9 floor like the rest of the package.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import PurePosixPath
from typing import Callable, Dict, List, Tuple, Union

import os_schedule_gen as sa
from sched_daily import DailySchedule, HourlySchedule, IntervalSchedule
from sched_escape import with_cli_option
from sched_task_xml import task_xml_warnings
from sched_weekly import MultiDaySchedule, WeeklySchedule

#: The artifacts the CLI can write, in the order they are rendered and printed.
TARGETS = ("task-xml", "systemd", "launchd", "cron")

Schedule = Union[
    WeeklySchedule, MultiDaySchedule, DailySchedule, HourlySchedule, IntervalSchedule
]
Files = List[Tuple[str, bytes]]


def _task_xml(
    schedule: Schedule,
    args: argparse.Namespace,
    start: date,
    env: Dict[str, str],
    prog: str,
) -> Files:
    """``<name>.xml``, UTF-16 with its byte-order mark, as ``schtasks /XML`` expects."""
    if env:
        raise ValueError(
            "--env is not supported by Task Scheduler XML "
            "(pass --target systemd --target launchd --target cron, or omit --env)"
        )
    xml = sa.build_task_xml(
        schedule,
        args.program,
        None,
        start,
        task_name="\\" + args.name,
        description=args.description,
        args=tuple(args.arg or ()),
        working_directory=args.working_directory,
        execution_limit=f"PT{args.time_limit_minutes}M",
        logon_type=args.logon_type,
    )
    for warning in task_xml_warnings(
        args.program, args.arg or (), args.working_directory
    ):
        print(f"{prog}: {warning}", file=sys.stderr)
    return [(f"{args.name}.xml", xml.encode("utf-16"))]


def _systemd(
    schedule: Schedule,
    args: argparse.Namespace,
    start: date,
    env: Dict[str, str],
    _prog: str,
) -> Files:
    """``<name>.service`` and ``<name>.timer``."""
    service, timer = sa.build_systemd_units(
        schedule,
        args.program,
        None,
        args.path_env or "",
        unit_basename=args.name,
        description=args.description,
        args=tuple(args.arg or ()),
        working_directory=args.working_directory,
        time_limit_seconds=args.time_limit_minutes * 60,
        environment=env,
    )
    return [
        (f"{args.name}.service", service.encode("utf-8")),
        (f"{args.name}.timer", timer.encode("utf-8")),
    ]


def _launchd(
    schedule: Schedule,
    args: argparse.Namespace,
    start: date,
    env: Dict[str, str],
    _prog: str,
) -> Files:
    """``<name>.plist``, logging to ``<log-dir>/<name>.{out,err}.log`` when asked."""
    logs = PurePosixPath(args.log_dir) if args.log_dir is not None else None
    plist = sa.build_launchd_plist(
        schedule,
        args.program,
        None,
        None,
        args.path_env or "",
        label=args.name,
        args=tuple(args.arg or ()),
        working_directory=args.working_directory,
        log_paths=(
            (str(logs / f"{args.name}.out.log"), str(logs / f"{args.name}.err.log"))
            if logs is not None
            else None
        ),
        environment=env,
    )
    return [(f"{args.name}.plist", plist)]


def _cron(
    schedule: Schedule,
    args: argparse.Namespace,
    start: date,
    env: Dict[str, str],
    _prog: str,
) -> Files:
    """``<name>.crontab``: the one line, then a newline, as crontab(5) needs."""
    line = sa.build_cron_line(
        schedule,
        args.program,
        None,
        args.path_env or "",
        args=tuple(args.arg or ()),
        working_directory=args.working_directory,
        environment=env,
    )
    return [(f"{args.name}.crontab", (line + "\n").encode("utf-8"))]


_RENDERERS: Dict[
    str, Callable[[Schedule, argparse.Namespace, date, Dict[str, str], str], Files]
] = {
    "task-xml": _task_xml,
    "systemd": _systemd,
    "launchd": _launchd,
    "cron": _cron,
}


def render_all(
    schedule: Schedule,
    args: argparse.Namespace,
    start: date,
    env: Dict[str, str],
    *,
    prog: str,
) -> Union[Files, str]:
    """Every chosen target's ``(name, bytes)`` pairs, or the refusal that stopped one."""
    chosen = [target for target in TARGETS if target in (args.target or TARGETS)]
    files: Files = []
    for target in chosen:
        try:
            files += _RENDERERS[target](schedule, args, start, env, prog)
        except (ValueError, UnicodeEncodeError) as exc:
            return f"cannot render the {target} target: {with_cli_option(str(exc))}"
    return files


def write_stdout(files: Files) -> int:
    """Print rendered files to stdout, adding headers when more than one is emitted."""
    for name, data in files:
        text = data.decode("utf-16") if name.endswith(".xml") else data.decode("utf-8")
        if name.endswith(".xml"):
            text = text.replace('encoding="UTF-16"', 'encoding="UTF-8"', 1)
        if len(files) > 1:
            sys.stdout.write(f"--- {name} ---\n")
        sys.stdout.write(text)
        if not text.endswith("\n"):
            sys.stdout.write("\n")
    return 0

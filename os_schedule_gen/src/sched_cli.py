"""The command line's work: check the options, render the chosen targets, write the files.

Private to os_schedule_gen. The parser itself is built in ``os_schedule_gen.py``; the
argparse ``type=`` converters, the help texts that are not one line, and everything after
parsing live here. The parent imports this module only inside its CLI functions, so a
consumer importing the library for its builders never loads it, nor ``help_formatter`` and
``stdio_utf8``, which this module puts on ``sys.path``.

Entry point assumptions: ``main`` parses with the parent's ``build_parser`` and hands the
namespace to ``run``, which reads the output
directory, writes only inside it, and prints one path per written file on stdout. Every
refusal goes to stderr with the exit code the epilog states.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import secrets
import sys
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, List, Optional, Tuple, Union

if TYPE_CHECKING:
    from sched_install import InstallHost

# The two sibling libraries the parser needs, resolved from this file's own location
# (<root>/os_schedule_gen/src/), never from the working directory.
_UTILITIES = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_UTILITIES / "help_formatter"))
sys.path.insert(0, str(_UTILITIES / "stdio_utf8"))

import os_schedule_gen as sa  # noqa: E402 - the builders this front end renders through
import stdio_utf8  # noqa: E402 - reached by the insert above
from sched_daily import (  # noqa: E402
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
    DailySchedule,
    parse_daily_time,
)
from sched_escape import (  # noqa: E402
    cli_input_refusal,
    is_valid_job_name,
    parse_env_pairs,
    refuse_line_breaks,
)
from sched_render import TARGETS, Files, render_all, write_stdout  # noqa: E402, F401
from sched_weekly import resolve_cli_schedule  # noqa: E402

#: The exit codes the epilog states.
EXIT_WRITTEN, EXIT_EXISTS, EXIT_BAD_INPUT = 0, 1, 2
#: Mode each written file is created with: user read-write only, because generated
#: scheduler files can carry environment variables and arguments in plaintext.
_FILE_MODE = 0o600
#: Mode used when creating a missing ``--output-dir``.
_DIR_MODE = 0o700
#: Flags for opening ``--output-dir`` on POSIX without following symlinks.
_DIR_OPEN_FLAGS = (
    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)
#: Flags for creating a temporary file: never an existing name or a symlink (O_EXCL), and
#: binary on Windows, whose C runtime would otherwise turn each \n into \r\n.
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
#: Fresh temporary names tried before giving up; a collision means a name was taken.
_TEMPORARY_ATTEMPTS = 100
#: The largest --time-limit-minutes: one year. Beyond it systemd ignores TimeoutStartSec
#: and the Task Scheduler schema refuses the duration, so a larger value is a mistake.
MAX_TIME_LIMIT_MINUTES = 365 * 24 * 60
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

# Line breaks written in: the parent's formatter keeps them, as it must for the epilog.
DESCRIPTION = (
    "Render one schedule into the files each platform's scheduler reads (Task Scheduler\n"
    "XML, a systemd .service/.timer pair, a launchd plist, and a crontab line) and write\n"
    "them into --output-dir (created if missing), print them to --stdout, or preview/apply\n"
    "native registration via --install / --uninstall (dry-run unless --apply is given)."
)
EPILOG = """\
Prerequisites: none; --output-dir is created if missing. With --output-dir or --stdout
register each file with its own scheduler yourself (schtasks /Create /XML, systemctl
--user enable, launchctl bootstrap, crontab); pass --install or --uninstall (with
--apply to execute) to preview or perform registration directly (cron is emit-only).

Exit codes:
  0  every file was written (or printed to --stdout), or the install/uninstall ran
  1  a destination already exists and --force was not given; nothing was written
  2  bad input (an option refused, a non-directory --output-dir, a value a format
     cannot hold), a file could not be written, or an install/uninstall command failed;
     the reason is on stderr

An argument starting with "-" is given with "=": --arg=--mode.

Task Scheduler expands %%NAME%% environment references in the task's command, its
arguments, and its working directory, and offers no escape for them: a literal
%%NAME%% in a Task XML value is replaced when the task runs.

Example (daily at 02:30, every target, into ./out):
  %(prog)s --name nightly-report --time 02:30 --program /usr/bin/python3 \\
    --arg /opt/example/report.py --arg=--mode --arg run --output-dir ./out
"""

#: Each option's ``--help`` text, keyed short; the parent binds them to the options.
HELP = {
    "name": (
        "Job name: the systemd unit, the launchd Label, the task \\<name>, and every "
        "file name. Letters, digits, '.', '_', and '-' only, starting with a letter "
        "or digit."
    ),
    "time": (
        "24-hour time of day it fires (required unless --every-hour, --every-minutes, "
        "or --uninstall)."
    ),
    "day": "Fire weekly on this day, repeatable; fires every day when omitted.",
    "hourly": (
        "Fire every hour at --time's minute (or :00 when --time is omitted; "
        "cannot be combined with --day or --every-minutes)."
    ),
    "interval": (
        f"Repeat every N minutes ({MIN_INTERVAL_MINUTES}..{MAX_INTERVAL_MINUTES}); "
        "cannot be combined with --time, --day, or --every-hour."
    ),
    "program": "The executable to run.",
    "arg": (
        "One argument word for the program, repeatable, in order. Write a word "
        "starting with '-' as --arg=--mode."
    ),
    "env": (
        "Environment variable KEY=VAL, repeatable (systemd, launchd, cron; refused for "
        "task-xml). Use --path-env for PATH. Do not pass secrets here or in --arg; "
        "generated files store them in plaintext."
    ),
    "out": "Directory the files are written into (created if missing).",
    "stdout": "Print rendered output to stdout instead of writing files.",
    "install": "Preview (or with --apply, perform) OS scheduler installation.",
    "uninstall": "Preview (or with --apply, perform) OS scheduler removal for --name.",
    "apply": "Execute the --install or --uninstall plan instead of dry-run output.",
    "target": "An artifact to write, repeatable; all four when omitted.",
    # The parser gives --force a default of None, not False, so the formatter hides it
    # as it hides every other unset default.
    "force": "Overwrite files that already exist.",
    "description": (
        "systemd Description= and the task's Description; 'Scheduled job <name>' "
        "when omitted."
    ),
    "work": (
        "The working directory in every artifact (cron enters it with cd); each "
        "scheduler's own default when omitted. Must be absolute; systemd and cron "
        "need a POSIX one."
    ),
    "path": "PATH for the job under systemd, launchd, and cron; inherited when omitted.",
    "logs": (
        "An absolute directory for launchd's StandardOutPath and StandardErrorPath, "
        "<DIR>/<name>.out.log and .err.log; launchd discards the output when omitted."
    ),
    "limit": (
        "The task's ExecutionTimeLimit (PT<n>M) and systemd's TimeoutStartSec; "
        f"at most {MAX_TIME_LIMIT_MINUTES} (one year)."
    ),
    "logon": "The Task XML logon type.",
    "start": "The task's StartBoundary date, 'not before'; today when omitted.",
}


def job_name(value: str) -> str:
    """The argparse ``type=`` for ``--name``: :func:`sched_escape.is_valid_job_name`."""
    if not is_valid_job_name(value):
        raise argparse.ArgumentTypeError(
            f"use letters, digits, '.', '_', and '-' only, starting with a letter or "
            f"digit (1..128 chars, not a reserved Windows name): {value!r}"
        )
    return value


def clock_time(value: str) -> DailySchedule:
    """The argparse ``type=`` for ``--time``: a 24-hour ``HH:MM``, as a daily instant."""
    schedule = parse_daily_time(value)
    if schedule is None:
        raise argparse.ArgumentTypeError(f"not a 24-hour HH:MM time: {value!r}")
    return schedule


def iso_date(value: str) -> date:
    """The argparse ``type=`` for ``--start-date``: exactly ``YYYY-MM-DD``, a real date."""
    if _ISO_DATE.fullmatch(value) is not None:
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            pass  # the right shape, but no such day: refused below with every other miss
    raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r}")


def positive_int(value: str) -> int:
    """The argparse ``type=`` for ``--time-limit-minutes``: a whole number, 1 to a year."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not 1 <= number <= MAX_TIME_LIMIT_MINUTES:
        raise argparse.ArgumentTypeError(
            f"not a whole number from 1 to {MAX_TIME_LIMIT_MINUTES}: {value!r}"
        )
    return number


def interval_minutes(value: str) -> int:
    """The argparse ``type=`` for ``--every-minutes``: 1..1440."""
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not MIN_INTERVAL_MINUTES <= number <= MAX_INTERVAL_MINUTES:
        raise argparse.ArgumentTypeError(
            f"not a whole number from {MIN_INTERVAL_MINUTES} to "
            f"{MAX_INTERVAL_MINUTES}: {value!r}"
        )
    return number


def _prog() -> str:
    """This program's name, from argv[0], for every message it prints."""
    return os.path.basename(sys.argv[0])


def _refuse(message: str) -> int:
    """Print *message* on stderr under the program's name; return the bad-input code."""
    print(f"{_prog()}: {message}", file=sys.stderr)
    return EXIT_BAD_INPUT


def _open_output_dir(path: Path) -> Optional[int]:
    """Anchor *path* as a POSIX directory fd without following symlinks (None on Windows)."""
    if os.name != "posix":  # pragma: no cover - Windows lacks dir_fd
        return None
    return os.open(path, _DIR_OPEN_FLAGS)


def _name_exists(path: Path, dir_fd: Optional[int]) -> bool:
    """True when *path* already exists (including as a dangling symlink)."""
    if dir_fd is None:  # pragma: no cover - Windows lacks dir_fd
        return os.path.lexists(path)
    try:
        os.lstat(path.name, dir_fd=dir_fd)
    except FileNotFoundError:
        return False
    return True


def _create_temporary(path: Path, dir_fd: Optional[int]) -> "Tuple[int, str]":
    """Create a fresh mode-0600 temporary file beside *path*: returns (fd, name)."""
    for _attempt in range(_TEMPORARY_ATTEMPTS):
        leaf = f".{path.name}.{secrets.token_hex(8)}"
        name = leaf if dir_fd is not None else str(path.parent / leaf)
        try:
            return os.open(name, _CREATE_FLAGS, _FILE_MODE, dir_fd=dir_fd), name
        except FileExistsError:
            continue  # someone holds that name; draw another
    raise OSError(f"no free temporary name beside {path}")


def _write_atomically(
    path: Path, data: bytes, *, force: bool, dir_fd: Optional[int]
) -> None:
    """Write *data* to *path* atomically, refusing overwrite when *force* is false."""
    handle, temporary = _create_temporary(path, dir_fd)
    target: Union[str, Path] = path.name if dir_fd is not None else path
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        if force:
            os.replace(temporary, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            os.link(temporary, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            os.unlink(temporary, dir_fd=dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=dir_fd)
        raise


def _write_all(
    files: "List[Tuple[Path, bytes]]", *, force: bool, dir_fd: Optional[int]
) -> int:
    """Write each file and print its path; exit 1 on race-exists, 2 on write error."""
    wrote_any = False
    for path, data in files:
        try:
            _write_atomically(path, data, force=force, dir_fd=dir_fd)
        except FileExistsError:
            print(f"{_prog()}: {path} already exists", file=sys.stderr)
            note = (
                "stopped after writing earlier file(s); pass --force to overwrite"
                if wrote_any
                else "nothing was written; pass --force to overwrite"
            )
            print(f"{_prog()}: {note}", file=sys.stderr)
            return EXIT_EXISTS
        except OSError as exc:
            return _refuse(f"could not write {path}: {exc}")
        wrote_any = True
        print(path, file=sys.stdout)
    return EXIT_WRITTEN


def _validate_and_render(
    args: argparse.Namespace, *, today: Callable[[], date]
) -> "Union[Files, int]":
    """Validate schedule/program options and render targets; return Files or exit code."""
    if not args.program:
        return _refuse("--program is required")
    refusal = cli_input_refusal(
        program=args.program,
        description=args.description,
        working_directory=args.working_directory,
        path_env=args.path_env,
        log_dir=args.log_dir,
        args=args.arg or (),
        env=args.env or (),
    )
    if refusal is not None:
        return _refuse(refusal)
    env = parse_env_pairs(args.env)
    if isinstance(env, str):
        return _refuse(env)
    schedule = resolve_cli_schedule(
        args.time, args.day, bool(args.every_hour), args.every_minutes
    )
    if isinstance(schedule, str):
        return _refuse(schedule)
    if args.description is None:
        args.description = f"Scheduled job {args.name}"
    rendered = render_all(schedule, args, args.start_date or today(), env, prog=_prog())
    if isinstance(rendered, str):
        return _refuse(rendered)
    return rendered


def run(
    args: argparse.Namespace,
    *,
    today: Callable[[], date] = date.today,
    host: Optional[InstallHost] = None,
) -> int:
    """Render and write (or install/uninstall) the schedule *args* asks for."""
    if args.apply and not (args.install or args.uninstall):
        return _refuse("--apply is only valid with --install or --uninstall")
    if args.install or args.uninstall:
        import sched_install

        return sched_install.run_install_or_uninstall(
            args,
            host=host,
            render_fn=lambda: _validate_and_render(args, today=today),
            write_fn=_write_atomically,
            refuse_fn=_refuse,
            prog=_prog(),
        )
    if not args.stdout:
        try:
            refuse_line_breaks(output_dir=str(args.output_dir))
        except ValueError as exc:
            return _refuse(str(exc).replace("output_dir", "--output-dir", 1))
        if args.output_dir.is_symlink() or (
            args.output_dir.exists() and not args.output_dir.is_dir()
        ):
            return _refuse(
                f"--output-dir exists and is not a directory: {args.output_dir}"
            )
    rendered = _validate_and_render(args, today=today)
    if isinstance(rendered, int):
        return rendered
    if args.stdout:
        return write_stdout(rendered)
    files = [(args.output_dir / name, data) for name, data in rendered]
    try:
        args.output_dir.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
        dir_fd = _open_output_dir(args.output_dir)
    except OSError as exc:
        return _refuse(f"could not create {args.output_dir}: {exc}")
    try:
        existing = [path for path, _data in files if _name_exists(path, dir_fd)]
        if existing and not args.force:
            for path in existing:
                print(f"{_prog()}: {path} already exists", file=sys.stderr)
            print(
                f"{_prog()}: nothing was written; pass --force to overwrite",
                file=sys.stderr,
            )
            return EXIT_EXISTS
        return _write_all(files, force=bool(args.force), dir_fd=dir_fd)
    finally:
        if dir_fd is not None:  # pragma: no branch - POSIX always opens an int fd
            os.close(dir_fd)


def main(argv: Optional[List[str]] = None) -> int:
    """Parse *argv* with the parent's parser, then :func:`run`; returns the exit code."""
    # A piped stdout inherits the locale code page on Windows, which cannot encode a
    # non-ASCII path; force UTF-8 before printing anything.
    stdio_utf8.force_utf8_streams(sys.stdout, sys.stderr)
    return run(sa.build_parser().parse_args(argv))

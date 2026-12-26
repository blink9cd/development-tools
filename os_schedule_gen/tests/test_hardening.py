#!/usr/bin/env python3
"""Security and validation hardening regression tests for os_schedule_gen."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import os_schedule_gen as sa
import sched_cli
from sched_escape import validated_environment

_PROGRAM = "/opt/example/bin/report"
_DAILY = sa.DailySchedule(6, 30)
_START = date(2026, 1, 5)
EXPECTED_PUBLIC_SURFACE = frozenset(
    {
        "ASSOCIATED_KEY",
        "BACKEND_CRON_EMIT",
        "BACKEND_LAUNCHD",
        "BACKEND_SYSTEMD",
        "BACKEND_TASK_SCHEDULER",
        "DAYS",
        "LAUNCHD_LABEL",
        "LOGON_TYPES",
        "NO_APPS",
        "NO_ENVIRONMENT",
        "RUN_TIME_LIMIT_HOURS",
        "RUN_TIME_LIMIT_SECONDS",
        "SYSTEMD_UNIT_BASENAME",
        "TASK_NAME",
        "AtLogon",
        "DailyAt",
        "DailySchedule",
        "HourlySchedule",
        "IntervalSchedule",
        "MultiDaySchedule",
        "RepeatEvery",
        "RestartPolicy",
        "Schedule",
        "TaskTrigger",
        "WeeklyAt",
        "WeeklySchedule",
        "associated_entry",
        "build_cron_line",
        "build_launchd_plist",
        "build_parser",
        "build_systemd_units",
        "build_task_xml",
        "launchd_interval",
        "launchd_plist_path",
        "logs_dir",
        "main",
        "parse_daily_time",
        "parse_schedule",
        "render_task_xml",
        "requires_elevation",
        "select_backend",
        "systemd_unit_dir",
        "trigger_for_schedule",
    }
)


def _run(*argv: str) -> tuple[int, str, str]:
    """Invoke ``sa.main`` capturing stdout, stderr, and exit code."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = sa.main(list(argv))
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


class OutputDirAndAtomicPublishTests(unittest.TestCase):
    """0700 dir creation, symlink refusal, and atomic no-overwrite publish."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)

    def _base(self, out_dir: Path, *extra: str) -> list[str]:
        return [
            "--name",
            "job",
            "--time",
            "06:30",
            "--program",
            _PROGRAM,
            "--start-date",
            "2026-01-05",
            "--target",
            "cron",
            "--output-dir",
            str(out_dir),
            *extra,
        ]

    @unittest.skipIf(os.name == "nt", "POSIX directory permission bits")
    def test_created_output_dir_uses_0700_mode(self) -> None:
        nested = self.root / "private-out"
        previous = os.umask(0o022)
        try:
            code, _out, err = _run(*self._base(nested))
        finally:
            os.umask(previous)
        self.assertEqual(code, 0, err)
        self.assertEqual(nested.stat().st_mode & 0o777, 0o700)

    def test_help_warns_against_secrets_in_env_or_arg(self) -> None:
        text = " ".join(sa.build_parser().format_help().lower().split())
        self.assertIn("secret", text)
        self.assertIn("plaintext", text)

    @unittest.skipIf(os.name == "nt", "POSIX symlinks")
    def test_symlink_output_dir_is_refused(self) -> None:
        real_dir = self.root / "real"
        real_dir.mkdir()
        link = self.root / "link"
        os.symlink(real_dir, link)
        code, _out, err = _run(*self._base(link))
        self.assertEqual(code, 2, err)
        self.assertIn("--output-dir", err)
        self.assertEqual(list(real_dir.iterdir()), [])

    def test_concurrent_file_creation_without_force_returns_exists(self) -> None:
        target = self.root / "job.crontab"
        real_link = os.link

        def race_link(src: str, dst: str, **kwargs: object) -> None:
            target.write_bytes(b"raced\n")
            real_link(src, dst, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(sched_cli.os, "link", side_effect=race_link):
            code, out, err = _run(*self._base(self.root))
        self.assertEqual(code, 1, err)
        self.assertEqual(out, "")
        self.assertIn("already exists", err)
        self.assertEqual(target.read_bytes(), b"raced\n")
        self.assertEqual([p.name for p in self.root.iterdir()], ["job.crontab"])

    def test_partial_write_race_does_not_claim_nothing_was_written(self) -> None:
        calls = 0

        def second_races(_src: str, _dst: str, **_kwargs: object) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise FileExistsError("raced on second file")

        with (
            mock.patch.object(sched_cli.os, "link", side_effect=second_races),
            mock.patch.object(sched_cli.os, "unlink"),
        ):
            code, _out, err = _run(
                "--name",
                "job",
                "--time",
                "06:30",
                "--program",
                _PROGRAM,
                "--target",
                "systemd",
                "--output-dir",
                str(self.root),
            )
        self.assertEqual(code, 1)
        self.assertNotIn("nothing was written", err)
        self.assertIn("--force", err)


class TaskXmlWarningTests(unittest.TestCase):
    """Stderr warnings for Task Scheduler %NAME% expansion and .bat/.cmd targets."""

    def test_warns_on_percent_expansion_in_task_xml_fields(self) -> None:
        for extra in (
            ("--program", r"C:\Tools\%APP%\run.exe"),
            ("--program", _PROGRAM, "--arg", "%PATH%"),
            ("--program", _PROGRAM, "--working-directory", r"C:\%TEMP%\work"),
        ):
            with self.subTest(extra=extra):
                code, _out, err = _run(
                    "--name",
                    "job",
                    "--time",
                    "06:30",
                    "--target",
                    "task-xml",
                    "--stdout",
                    *extra,
                )
                self.assertEqual(code, 0, err)
                self.assertIn("warning", err.lower())
                self.assertIn("%NAME%", err)

    def test_warns_on_bat_or_cmd_program_for_task_xml_only(self) -> None:
        for program in (
            r"C:\Tools\run.BAT",
            r"C:\Tools\run.cmd",
            r"C:\Tools\run.bat ",
            r"C:\Tools\run.cmd.",
            "cmd",
            r"C:\Windows\System32\cmd.exe",
            "%COMSPEC%",
            "%comspec%",
            "cmd.exe::$DATA",
            "run.bat::$DATA",
        ):
            with self.subTest(program=program):
                code, _out, err = _run(
                    "--name",
                    "job",
                    "--time",
                    "06:30",
                    "--program",
                    program,
                    "--arg=--mode",
                    "--target",
                    "task-xml",
                    "--stdout",
                )
                self.assertEqual(code, 0, err)
                self.assertIn("warning", err.lower())
                self.assertIn("cmd.exe", err)
        code, _out, err = _run(
            "--name",
            "job",
            "--time",
            "06:30",
            "--program",
            "/opt/run.cmd",
            "--target",
            "cron",
            "--stdout",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")

    def test_refuses_cmd_or_bat_with_unsafe_args_for_task_xml(self) -> None:
        targets = (
            "cmd",
            r"C:\Windows\System32\CMD.EXE",
            r"C:\Windows\System32\cmd.exe ",
            r"C:\Tools\run.bat",
            r"C:\Tools\run.bat ",
            r"C:\Tools\run.cmd.",
            "%COMSPEC%",
            "%comspec%",
            "cmd.exe::$DATA",
            "run.bat::$DATA",
        )
        for program in targets:
            for bad_arg in ('a"b', "a&b", "a|b", "a>b", "a<b", "a^b", "%PATH%"):
                with self.subTest(program=program, bad_arg=bad_arg):
                    with self.assertRaises(ValueError):
                        sa.build_task_xml(
                            _DAILY, program, None, _START, args=(bad_arg,)
                        )
                    code, _out, err = _run(
                        "--name",
                        "job",
                        "--time",
                        "06:30",
                        "--program",
                        program,
                        "--arg",
                        bad_arg,
                        "--target",
                        "task-xml",
                        "--stdout",
                    )
                    self.assertEqual(code, 2, err)
                    self.assertIn("cmd.exe", err)
        with self.assertRaises(ValueError):
            sa.build_task_xml(_DAILY, "cmd.exe", "a&b.py", _START, args=())


class SecretRedactionAndValidationTests(unittest.TestCase):
    """Redaction, launchd validation, controls, ISO-8601, empty program, and names."""

    def test_env_errors_omit_raw_values(self) -> None:
        sentinel = "REDACT_ME_VALUE_999"
        for bad_env in (sentinel, f"TOKEN={sentinel}\nNEXT=1"):
            with self.subTest(bad_env=bad_env):
                code, _out, err = _run(
                    "--name",
                    "job",
                    "--time",
                    "06:30",
                    "--program",
                    _PROGRAM,
                    "--target",
                    "cron",
                    "--env",
                    bad_env,
                    "--stdout",
                )
                self.assertEqual(code, 2)
                self.assertNotIn(sentinel, err)
        with self.assertRaises(ValueError) as ctx:
            validated_environment("", {"TOKEN": f"{sentinel}\nX"})
        self.assertNotIn(sentinel, str(ctx.exception))

    def test_validated_environment_refuses_bad_path_value(self) -> None:
        with self.assertRaises(ValueError):
            validated_environment("/usr/bin\n/evil", {})

    def test_build_launchd_plist_validates_env_dyld_logs_work_and_apps(self) -> None:
        with self.assertRaises(ValueError):
            sa.build_launchd_plist(
                _DAILY, _PROGRAM, None, None, "", environment={"1BAD": "x"}
            )
        with self.assertRaises(ValueError):
            sa.build_launchd_plist(
                _DAILY,
                _PROGRAM,
                None,
                None,
                "",
                environment={"DYLD_INSERT_LIBRARIES": "/tmp/x.dylib"},
            )
        with self.assertRaises(ValueError):
            sa.build_launchd_plist(_DAILY, _PROGRAM, None, None, "/usr/bin\n/evil")
        with self.assertRaises(ValueError):
            sa.build_launchd_plist(
                _DAILY, _PROGRAM, None, None, "", log_paths=("rel/out.log", "/tmp/e")
            )
        with self.assertRaises(ValueError):
            sa.build_launchd_plist(
                _DAILY, _PROGRAM, None, None, "", working_directory="/opt/a\nb"
            )
        with self.assertRaises(ValueError):
            sa.build_launchd_plist(
                _DAILY, _PROGRAM, None, None, "", apps=("local.app\x00",)
            )
        for bad_state in (Path("relative/state"), Path("/opt/state\nbad")):
            with self.subTest(state_dir=bad_state), self.assertRaises(ValueError):
                sa.build_launchd_plist(_DAILY, _PROGRAM, None, bad_state, "")

    def test_build_launchd_plist_refuses_non_posix_working_directory_and_script(
        self,
    ) -> None:
        for bad_dir in ("relative/dir", r"C:\work", ""):
            with self.subTest(working_directory=bad_dir), self.assertRaises(ValueError):
                sa.build_launchd_plist(
                    _DAILY, _PROGRAM, None, None, "", working_directory=bad_dir
                )
        for bad_script in ("relative/script.py", "script.py", r"C:\Tools\script.py"):
            with self.subTest(script=bad_script), self.assertRaises(ValueError):
                sa.build_launchd_plist(_DAILY, _PROGRAM, bad_script, None, "")

    def test_nul_and_control_in_output_dir_exits_two(self) -> None:
        for bad_dir in ("out\x00dir", "out\ndir", "out\x01dir"):
            with self.subTest(bad_dir=bad_dir):
                code, _out, err = _run(
                    "--name",
                    "job",
                    "--time",
                    "06:30",
                    "--program",
                    _PROGRAM,
                    "--target",
                    "cron",
                    "--output-dir",
                    bad_dir,
                )
                self.assertEqual(code, 2, err)
                self.assertIn("--output-dir", err)

    def test_a_drive_path_is_a_log_path_only_on_a_windows_host(self) -> None:
        """launchd reads one as relative, so no Mac or Linux host may write it."""
        logs = ("C:\\state\\out.log", "C:/state/err.log")
        if sys.platform == "win32":
            plist = sa.build_launchd_plist(
                _DAILY, _PROGRAM, None, None, "", log_paths=logs
            )
            self.assertIn(logs[1].encode(), plist)
        else:
            with self.assertRaises(ValueError):
                sa.build_launchd_plist(_DAILY, _PROGRAM, None, None, "", log_paths=logs)
        for relative in ("C:out.log", "logs\\out.log", ""):
            with self.subTest(path=relative), self.assertRaises(ValueError):
                sa.build_launchd_plist(
                    _DAILY, _PROGRAM, None, None, "", log_paths=("/tmp/o", relative)
                )

    def test_refuses_c1_bidi_nonchar_and_lone_surrogates(self) -> None:
        for bad in ("\x85", "\u202e", "\ufffe", "\uffff", "\ud800"):
            with self.subTest(char=hex(ord(bad))):
                with self.assertRaises(ValueError):
                    sa.build_task_xml(
                        _DAILY, _PROGRAM, None, _START, args=(f"a{bad}b",)
                    )
                with self.assertRaises(ValueError):
                    sa.build_systemd_units(
                        _DAILY, _PROGRAM, None, "", args=(f"a{bad}b",)
                    )
                with self.assertRaises(ValueError):
                    sa.build_cron_line(_DAILY, _PROGRAM, None, "", args=(f"a{bad}b",))
                with self.assertRaises(ValueError):
                    sa.build_launchd_plist(
                        _DAILY, _PROGRAM, None, None, "", args=(f"a{bad}b",)
                    )
                code, _out, err = _run(
                    "--name",
                    "job",
                    "--time",
                    "06:30",
                    "--program",
                    _PROGRAM,
                    "--arg",
                    f"a{bad}b",
                    "--stdout",
                )
                self.assertEqual(code, 2, err)

    def test_render_task_xml_validates_iso8601_execution_limit(self) -> None:
        trigger = (sa.RepeatEvery(5, datetime(2026, 1, 5, 6, 30)),)
        for valid in ("PT0S", "PT4H", "PT10M", "P1D", "P1DT2H30M5S"):
            with self.subTest(valid=valid):
                xml = sa.render_task_xml(
                    task_name=r"\Job",
                    description="x",
                    triggers=trigger,
                    logon_type="S4U",
                    command=_PROGRAM,
                    arguments="",
                    working_directory=None,
                    execution_limit=valid,
                )
                self.assertIn(f"<ExecutionTimeLimit>{valid}</ExecutionTimeLimit>", xml)
        for bad in ("", "P", "PT", "10M", "PT-5M", "not-a-duration"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sa.render_task_xml(
                    task_name=r"\Job",
                    description="x",
                    triggers=trigger,
                    logon_type="S4U",
                    command=_PROGRAM,
                    arguments="",
                    working_directory=None,
                    execution_limit=bad,
                )

    def test_empty_program_and_overlong_or_reserved_job_names_refused(self) -> None:
        for bad_prog in ("", "   "):
            with self.subTest(bad_prog=bad_prog):
                code, _out, err = _run(
                    "--name",
                    "job",
                    "--time",
                    "06:30",
                    "--program",
                    bad_prog,
                    "--stdout",
                )
                self.assertEqual(code, 2, err)
                self.assertIn("--program", err)
        too_long = "a" * 129
        with self.assertRaises(ValueError):
            sa.build_systemd_units(_DAILY, _PROGRAM, None, "", unit_basename=too_long)
        code, _out, err = _run(
            "--name", too_long, "--time", "06:30", "--program", _PROGRAM, "--stdout"
        )
        self.assertEqual(code, 2, err)
        for reserved in ("CON", "nul", "COM1", "lpt9.job", "aux.txt"):
            with self.subTest(reserved=reserved):
                with self.assertRaises(ValueError):
                    sa.build_systemd_units(
                        _DAILY, _PROGRAM, None, "", unit_basename=reserved
                    )
                code, _out, err = _run(
                    "--name",
                    reserved,
                    "--time",
                    "06:30",
                    "--program",
                    _PROGRAM,
                    "--stdout",
                )
                self.assertEqual(code, 2, err)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Tests for extended os_schedule_gen CLI options and schedule forms."""

from __future__ import annotations

import ast
import contextlib
import io
import plistlib
import tempfile
import unittest
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from unittest import mock

import os_schedule_gen as sa

_PROGRAM = "/opt/example/bin/report"
_START = date(2026, 1, 5)


def _run(*argv: str) -> tuple[int, str, str]:
    """Invoke ``sa.main`` capturing stdout, stderr, and exit code."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = sa.main(list(argv))
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue(), err.getvalue()


class OutputModeTests(unittest.TestCase):
    """Auto-mkdir for --output-dir and --stdout rendering."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)

    def _base(self, *extra: str) -> list[str]:
        return [
            "--name",
            "job",
            "--time",
            "06:30",
            "--program",
            _PROGRAM,
            "--start-date",
            "2026-01-05",
            *extra,
        ]

    def test_missing_nested_output_dir_is_created(self) -> None:
        nested = self.root / "a" / "b" / "out"
        code, out, err = _run(
            *self._base("--target", "cron", "--output-dir", str(nested))
        )
        self.assertEqual(code, 0, err)
        self.assertTrue((nested / "job.crontab").is_file())
        self.assertEqual(out.splitlines(), [str(nested / "job.crontab")])

    def test_missing_output_dir_not_created_on_validation_error(self) -> None:
        nested = self.root / "should-not-exist"
        code, _out, err = _run(
            "--name",
            "job",
            "--time",
            "06:30",
            "--program",
            _PROGRAM,
            "--working-directory",
            "relative",
            "--output-dir",
            str(nested),
        )
        self.assertEqual(code, 2, err)
        self.assertFalse(nested.exists())

    def test_output_dir_pointing_to_file_is_refused(self) -> None:
        regular = self.root / "not-a-dir"
        regular.write_bytes(b"hi")
        code, _out, err = _run(
            *self._base("--target", "cron", "--output-dir", str(regular))
        )
        self.assertEqual(code, 2)
        self.assertIn("--output-dir", err)

    def test_output_dir_mkdir_failure_exits_two(self) -> None:
        nested = self.root / "blocked"
        with mock.patch.object(Path, "mkdir", side_effect=OSError("read-only")):
            code, _out, err = _run(
                *self._base("--target", "cron", "--output-dir", str(nested))
            )
        self.assertEqual(code, 2)
        self.assertIn("could not create", err)

    def test_stdout_single_file_has_no_header(self) -> None:
        code, out, err = _run(*self._base("--target", "cron", "--stdout"))
        self.assertEqual(code, 0, err)
        self.assertEqual(out, f'30 6 * * * "{_PROGRAM}"\n')

    def test_stdout_task_xml_decodes_utf16(self) -> None:
        code, out, err = _run(*self._base("--target", "task-xml", "--stdout"))
        self.assertEqual(code, 0, err)
        self.assertIn('encoding="UTF-8"', out)
        self.assertNotIn('encoding="UTF-16"', out)
        self.assertIn("<URI>\\job</URI>", out)
        self.assertNotIn("\x00", out)
        ET.fromstring(out.encode("utf-8"))

    def test_exported_init_reexports_public_surface(self) -> None:
        root = Path(__file__).resolve().parents[1]
        paths = (root / "export/vendored/__init__.py", root / "__init__.py")
        init = next((p for p in paths if p.is_file()), None)
        if init is None:
            return
        body = ast.parse(init.read_text(encoding="utf-8")).body
        names = next(
            ast.literal_eval(n.value)
            for n in body
            if isinstance(n, ast.Assign)
            and isinstance(n.targets[0], ast.Name)
            and n.targets[0].id == "__all__"
        )
        expected = {
            "TASK_NAME",
            "SYSTEMD_UNIT_BASENAME",
            "LAUNCHD_LABEL",
            "NO_ENVIRONMENT",
            "Schedule",
            "trigger_for_schedule",
        }
        self.assertTrue(expected.issubset(names), expected - set(names))

    def test_stdout_multiple_files_prints_headers(self) -> None:
        code, out, err = _run(*self._base("--target", "systemd", "--stdout"))
        self.assertEqual(code, 0, err)
        self.assertIn("--- job.service ---\n", out)
        self.assertIn("--- job.timer ---\n", out)

    def test_stdout_and_output_dir_are_mutually_exclusive_and_one_required(
        self,
    ) -> None:
        code_both, _o, _e = _run(
            *self._base("--stdout", "--output-dir", str(self.root))
        )
        self.assertEqual(code_both, 2)
        code_neither, _o2, _e2 = _run(*self._base())
        self.assertEqual(code_neither, 2)


class EnvOptionTests(unittest.TestCase):
    """--env KEY=VAL across CLI and library builders."""

    def test_env_reaches_systemd_launchd_and_cron(self) -> None:
        code, out, err = _run(
            "--name",
            "job",
            "--time",
            "06:30",
            "--program",
            _PROGRAM,
            "--path-env",
            "/usr/bin",
            "--env",
            "FOO=bar baz",
            "--env",
            "EQ=a=b%1$x",
            "--target",
            "systemd",
            "--target",
            "launchd",
            "--target",
            "cron",
            "--stdout",
        )
        self.assertEqual(code, 0, err)
        self.assertIn('Environment="PATH=/usr/bin"\n', out)
        self.assertIn('Environment="FOO=bar baz"\n', out)
        self.assertIn('Environment="EQ=a=b%%1$x"\n', out)
        self.assertIn("<key>FOO</key>", out)
        self.assertIn("<string>bar baz</string>", out)
        self.assertIn('PATH="/usr/bin" FOO="bar baz" EQ="a=b\\%1\\$x" ', out)

    def test_env_refused_for_task_xml(self) -> None:
        code, _out, err = _run(
            "--name",
            "job",
            "--time",
            "06:30",
            "--program",
            _PROGRAM,
            "--env",
            "FOO=1",
            "--stdout",
        )
        self.assertEqual(code, 2)
        self.assertIn("task-xml", err)
        self.assertIn("--env", err)

    def test_env_refuses_bad_pairs_duplicates_and_path(self) -> None:
        for bad in ("NOEQUALS", "=val", "1BAD=x", "A-B=x", "PATH=/bin", "FOO=a\nb"):
            with self.subTest(bad=bad):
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
                    bad,
                    "--stdout",
                )
                self.assertEqual(code, 2, err)
                self.assertIn("--env", err)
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
            "DUP=1",
            "--env",
            "DUP=2",
            "--stdout",
        )
        self.assertEqual(code, 2)
        self.assertIn("DUP", err)

    def test_library_builders_validate_environment(self) -> None:
        daily = sa.DailySchedule(6, 30)
        for builder in (sa.build_systemd_units, sa.build_cron_line):
            with self.assertRaises(ValueError):
                builder(daily, _PROGRAM, None, "", environment={"PATH": "/bin"})  # type: ignore[operator]
            with self.assertRaises(ValueError):
                builder(daily, _PROGRAM, None, "", environment={"1BAD": "x"})  # type: ignore[operator]
            with self.assertRaises(ValueError):
                builder(daily, _PROGRAM, None, "", environment={"OK": "a\nb"})  # type: ignore[operator]


class ExtendedScheduleTests(unittest.TestCase):
    """Hourly, interval, and multi-day schedules on CLI and library."""

    def test_hourly_with_and_without_time(self) -> None:
        code, out, err = _run(
            "--name",
            "job",
            "--every-hour",
            "--time",
            "06:15",
            "--program",
            _PROGRAM,
            "--start-date",
            "2026-01-05",
            "--stdout",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("OnCalendar=*-*-* *:15\n", out)
        self.assertIn(f'15 * * * * "{_PROGRAM}"\n', out)
        self.assertIn("<Interval>PT60M</Interval>", out)
        self.assertIn("<StartBoundary>2026-01-05T00:15:00</StartBoundary>", out)

        plist = plistlib.loads(
            sa.build_launchd_plist(sa.HourlySchedule(15), _PROGRAM, None, None, "")
        )
        self.assertEqual(plist["StartCalendarInterval"], {"Minute": 15})

        code0, out0, err0 = _run(
            "--name",
            "job",
            "--every-hour",
            "--program",
            _PROGRAM,
            "--target",
            "cron",
            "--stdout",
        )
        self.assertEqual(code0, 0, err0)
        self.assertEqual(out0, f'0 * * * * "{_PROGRAM}"\n')

    def test_interval_across_targets_and_cron_divisibility(self) -> None:
        code, out, err = _run(
            "--name",
            "job",
            "--every-minutes",
            "15",
            "--program",
            _PROGRAM,
            "--start-date",
            "2026-01-05",
            "--stdout",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("OnBootSec=15min\nOnUnitActiveSec=15min\n", out)
        self.assertNotIn("Persistent=true", out)
        self.assertIn(f'*/15 * * * * "{_PROGRAM}"\n', out)
        self.assertIn("<Interval>PT15M</Interval>", out)
        self.assertIn("<key>StartInterval</key>\n\t<integer>900</integer>", out)

        expected_cron = {
            "1": "* * * * *",
            "60": "0 * * * *",
            "120": "0 */2 * * *",
            "1440": "0 0 * * *",
        }
        for minutes, fields in expected_cron.items():
            with self.subTest(minutes=minutes):
                c, o, e = _run(
                    "--name",
                    "job",
                    "--every-minutes",
                    minutes,
                    "--program",
                    _PROGRAM,
                    "--target",
                    "cron",
                    "--stdout",
                )
                self.assertEqual(c, 0, e)
                self.assertEqual(o, f'{fields} "{_PROGRAM}"\n')

        for bad_cron in ("7", "90", "300"):
            with self.subTest(bad_cron=bad_cron):
                c, _o, e = _run(
                    "--name",
                    "job",
                    "--every-minutes",
                    bad_cron,
                    "--program",
                    _PROGRAM,
                    "--target",
                    "cron",
                    "--stdout",
                )
                self.assertEqual(c, 2)
                self.assertIn("cron", e)

    def test_multiday_deduplicates_and_orders(self) -> None:
        code, out, err = _run(
            "--name",
            "job",
            "--time",
            "06:30",
            "--day",
            "Friday",
            "--day",
            "Monday",
            "--day",
            "Wednesday",
            "--day",
            "Monday",
            "--program",
            _PROGRAM,
            "--start-date",
            "2026-01-05",
            "--stdout",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("OnCalendar=Mon,Wed,Fri 06:30\n", out)
        self.assertIn(f'30 6 * * 1,3,5 "{_PROGRAM}"\n', out)
        self.assertIn("<DaysOfWeek><Monday /><Wednesday /><Friday /></DaysOfWeek>", out)

        multi = sa.MultiDaySchedule(("Monday", "Wednesday"), 6, 30)
        plist = plistlib.loads(sa.build_launchd_plist(multi, _PROGRAM, None, None, ""))
        self.assertEqual(
            plist["StartCalendarInterval"],
            [
                {"Weekday": 1, "Hour": 6, "Minute": 30},
                {"Weekday": 3, "Hour": 6, "Minute": 30},
            ],
        )

        weekend = sa.MultiDaySchedule(("Saturday", "Sunday"), 9, 0)
        self.assertEqual(weekend.cron_fields, "0 9 * * 0,6")

        c_dup, o_dup, e_dup = _run(
            "--name",
            "job",
            "--time",
            "06:30",
            "--day",
            "Monday",
            "--day",
            "Monday",
            "--program",
            _PROGRAM,
            "--target",
            "launchd",
            "--stdout",
        )
        self.assertEqual(c_dup, 0, e_dup)
        self.assertEqual(
            plistlib.loads(o_dup.encode("utf-8"))["StartCalendarInterval"],
            {"Weekday": 1, "Hour": 6, "Minute": 30},
        )

    def test_schedule_combinations_and_bounds_refused(self) -> None:
        bad_invocations = [
            ("--name", "job", "--program", _PROGRAM, "--stdout"),
            (
                "--name",
                "job",
                "--every-hour",
                "--day",
                "Monday",
                "--program",
                _PROGRAM,
                "--stdout",
            ),
            (
                "--name",
                "job",
                "--every-hour",
                "--every-minutes",
                "5",
                "--program",
                _PROGRAM,
                "--stdout",
            ),
            (
                "--name",
                "job",
                "--every-minutes",
                "5",
                "--day",
                "Monday",
                "--program",
                _PROGRAM,
                "--stdout",
            ),
            (
                "--name",
                "job",
                "--every-minutes",
                "5",
                "--time",
                "06:00",
                "--program",
                _PROGRAM,
                "--stdout",
            ),
            (
                "--name",
                "job",
                "--every-minutes",
                "0",
                "--program",
                _PROGRAM,
                "--stdout",
            ),
            (
                "--name",
                "job",
                "--every-minutes",
                "1441",
                "--program",
                _PROGRAM,
                "--stdout",
            ),
            (
                "--name",
                "job",
                "--every-minutes",
                "abc",
                "--program",
                _PROGRAM,
                "--stdout",
            ),
        ]
        for argv in bad_invocations:
            with self.subTest(argv=argv):
                code, _out, err = _run(*argv)
                self.assertEqual(code, 2, err)

    def test_schedule_dataclass_validation(self) -> None:
        for bad_min in (-1, 60, True, "5"):
            with self.assertRaises(ValueError):
                sa.HourlySchedule(bad_min)  # type: ignore[arg-type]
        for bad_int in (0, 1441, True, 1.5):
            with self.assertRaises(ValueError):
                sa.IntervalSchedule(bad_int)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            sa.MultiDaySchedule((), 6, 0)
        with self.assertRaises(ValueError):
            sa.MultiDaySchedule(("Monday", "Monday"), 6, 0)
        with self.assertRaises(ValueError):
            sa.MultiDaySchedule(("Funday",), 6, 0)


if __name__ == "__main__":
    unittest.main()

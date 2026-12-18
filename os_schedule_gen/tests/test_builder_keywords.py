#!/usr/bin/env python3
"""The keyword parameters that let a caller other than the sweep author its own job.

Every keyword defaults to the sweep's value, and the byte pins in the other suites hold
those defaults; this suite holds what each keyword changes when it is given. A *script* of
``None`` drops the script word, for a program run with its arguments alone, and with it the
working directory that would have been derived from that script's folder.

The Task XML is parsed with the standard-library parser, which is safe: its only input is
the string the code under test just produced.
"""

from __future__ import annotations

import inspect
import plistlib
import unittest
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path, PureWindowsPath
from unittest import mock

import os_schedule_gen as sa
from _fixtures import FAKE_PATH, FAKE_PYTHON, FAKE_SCRIPT

_NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
_WEEKLY = sa.WeeklySchedule(weekday="Monday", hour=4, minute=45)
_START = date(2026, 1, 5)
_PROGRAM = "/opt/example/bin/report"
_SAMPLES = Path(sa.__file__).resolve().parent / "samples"


def _exec_fields(xml: str) -> "dict[str, str | None]":
    """The task's Exec action, field by field; a missing field reads as None."""
    root = ET.fromstring(xml)
    return {
        tag: root.findtext(f"{_NS}Actions/{_NS}Exec/{_NS}{tag}")
        for tag in ("Command", "Arguments", "WorkingDirectory")
    }


class TaskXmlKeywordTests(unittest.TestCase):
    """``build_task_xml``'s keywords reach the task they name."""

    def test_every_keyword_reaches_its_element(self) -> None:
        xml = sa.build_task_xml(
            _WEEKLY,
            _PROGRAM,
            None,
            _START,
            task_name=r"\nightly-report",
            description="Nightly report",
            args=("--mode", "run"),
            working_directory=r"C:\work",
            execution_limit="PT30M",
            logon_type="InteractiveToken",
        )
        root = ET.fromstring(xml)
        self.assertEqual(
            root.findtext(f"{_NS}RegistrationInfo/{_NS}URI"), r"\nightly-report"
        )
        self.assertEqual(
            root.findtext(f"{_NS}RegistrationInfo/{_NS}Description"), "Nightly report"
        )
        self.assertEqual(
            root.findtext(f"{_NS}Settings/{_NS}ExecutionTimeLimit"), "PT30M"
        )
        self.assertEqual(
            root.findtext(f"{_NS}Principals/{_NS}Principal/{_NS}LogonType"),
            "InteractiveToken",
        )
        self.assertEqual(
            _exec_fields(xml),
            {
                "Command": _PROGRAM,
                "Arguments": "--mode run",
                "WorkingDirectory": r"C:\work",
            },
        )

    def test_no_script_and_no_directory_omits_the_working_directory(self) -> None:
        xml = sa.build_task_xml(_WEEKLY, _PROGRAM, None, _START, args=())
        self.assertEqual(
            _exec_fields(xml),
            {"Command": _PROGRAM, "Arguments": None, "WorkingDirectory": None},
        )

    def test_a_line_break_in_any_value_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            sa.build_task_xml(_WEEKLY, _PROGRAM, None, _START, description="a\nb")
        with self.assertRaises(ValueError):
            sa.build_task_xml(_WEEKLY, _PROGRAM, None, _START, working_directory="a\nb")
        for python, script, args in (
            ("a\rb", None, ()),
            (_PROGRAM, "a\0b", ()),
            (_PROGRAM, None, ("a\nb",)),
        ):
            with self.subTest(python=python, script=script, args=args):
                with self.assertRaises(ValueError):
                    sa.build_task_xml(_WEEKLY, python, script, _START, args=args)

    def test_a_task_name_outside_the_safe_shape_is_refused(self) -> None:
        # A leading backslash, then backslash-separated segments each in the job-name
        # set: a ".." segment, markup, or an empty segment is not a task path.
        for name in (
            "",
            "\\",
            "nightly",
            r"\a\..\b",
            r"\a\\b",
            "\\a\\",
            "<Evil/>",
            r"\<Evil/>",
            r"\a b",
            r"\-x",
            r"\.x",
            r"\a/b",
        ):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    sa.build_task_xml(_WEEKLY, _PROGRAM, None, _START, task_name=name)

    def test_a_task_name_in_the_safe_shape_is_kept(self) -> None:
        for name in (sa.TASK_NAME, r"\Maintenance\NightlyReport", r"\nightly-report"):
            with self.subTest(name=name):
                xml = sa.build_task_xml(_WEEKLY, _PROGRAM, None, _START, task_name=name)
                uri = ET.fromstring(xml).findtext(f"{_NS}RegistrationInfo/{_NS}URI")
                self.assertEqual(uri, name)


class SystemdKeywordTests(unittest.TestCase):
    """``build_systemd_units``' keywords reach the units they name."""

    def setUp(self) -> None:
        self.service, self.timer = sa.build_systemd_units(
            _WEEKLY,
            _PROGRAM,
            None,
            "",
            unit_basename="nightly-report",
            description="Nightly report",
            args=("--mode", "run"),
            working_directory="/opt/example",
            time_limit_seconds=1800,
        )

    def test_the_service_runs_the_program_with_its_arguments(self) -> None:
        self.assertIn(f'ExecStart="{_PROGRAM}" --mode run\n', self.service)
        self.assertIn("WorkingDirectory=/opt/example\n", self.service)
        self.assertIn("TimeoutStartSec=1800\n", self.service)

    def test_both_units_carry_the_description_and_the_timer_names_the_service(
        self,
    ) -> None:
        self.assertIn("Description=Nightly report\n", self.service)
        self.assertIn("Description=Nightly report\n", self.timer)
        self.assertIn("Unit=nightly-report.service\n", self.timer)

    def test_no_script_and_no_directory_omits_the_working_directory(self) -> None:
        service, _timer = sa.build_systemd_units(_WEEKLY, _PROGRAM, None, "", args=())
        self.assertIn(f'ExecStart="{_PROGRAM}"\n', service)
        self.assertNotIn("WorkingDirectory", service)

    def test_a_percent_in_the_description_is_doubled(self) -> None:
        service, _timer = sa.build_systemd_units(
            _WEEKLY, _PROGRAM, None, "", description="50% of %n"
        )
        self.assertIn("Description=50%% of %%n\n", service)

    def test_a_description_systemd_would_misread_is_refused(self) -> None:
        for description in ("ends in \\", " leading", "trailing ", "a\nb"):
            with self.subTest(description=description):
                with self.assertRaises(ValueError):
                    sa.build_systemd_units(
                        _WEEKLY, _PROGRAM, None, "", description=description
                    )

    def test_a_working_directory_systemd_would_misread_is_refused(self) -> None:
        for directory in ("relative", "/opt/a\\", "/opt/a ", "~/x", "-/opt"):
            with self.subTest(directory=directory):
                with self.assertRaises(ValueError):
                    sa.build_systemd_units(
                        _WEEKLY, _PROGRAM, None, "", working_directory=directory
                    )

    def test_a_unit_name_outside_the_safe_set_is_refused(self) -> None:
        for name in ("", "a b", "a/b", "a@b", "a\nb", "%n", "-x", ".x", ".", ".."):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    sa.build_systemd_units(
                        _WEEKLY, _PROGRAM, None, "", unit_basename=name
                    )

    def test_a_time_limit_that_is_not_a_positive_int_is_refused(self) -> None:
        for limit in (0, -1, True, 1.5):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    sa.build_systemd_units(
                        _WEEKLY,
                        _PROGRAM,
                        None,
                        "",
                        time_limit_seconds=limit,  # type: ignore[arg-type] # non-int is the test
                    )


class LaunchdKeywordTests(unittest.TestCase):
    """``build_launchd_plist``'s new keywords, and its optional script and state dir."""

    def test_explicit_logs_and_directory_replace_the_derived_ones(self) -> None:
        plist = plistlib.loads(
            sa.build_launchd_plist(
                _WEEKLY,
                _PROGRAM,
                None,
                None,
                "",
                label="nightly-report",
                args=("--mode", "run"),
                working_directory="/opt/example",
                log_paths=("/var/tmp/r.out.log", "/var/tmp/r.err.log"),
            )
        )
        self.assertEqual(plist["ProgramArguments"], [_PROGRAM, "--mode", "run"])
        self.assertEqual(plist["WorkingDirectory"], "/opt/example")
        self.assertEqual(plist["StandardOutPath"], "/var/tmp/r.out.log")
        self.assertEqual(plist["StandardErrorPath"], "/var/tmp/r.err.log")

    def test_no_script_no_state_dir_and_no_logs_omit_those_keys(self) -> None:
        plist = plistlib.loads(
            sa.build_launchd_plist(_WEEKLY, _PROGRAM, None, None, "", args=())
        )
        self.assertEqual(plist["ProgramArguments"], [_PROGRAM])
        for key in ("WorkingDirectory", "StandardOutPath", "StandardErrorPath"):
            self.assertNotIn(key, plist)

    def test_the_state_dir_still_derives_the_logs_when_no_paths_are_given(self) -> None:
        plist = plistlib.loads(
            sa.build_launchd_plist(
                _WEEKLY, FAKE_PYTHON, FAKE_SCRIPT, Path("/var/tmp/state"), FAKE_PATH
            )
        )
        self.assertEqual(
            plist["StandardOutPath"], "/var/tmp/state/logs/launchd.out.log"
        )

    def test_state_dir_logs_always_render_as_posix_paths(self) -> None:
        # Generating a macOS launchd plist on Windows passes a WindowsPath state_dir;
        # the rendered log paths must still use POSIX forward slashes.
        with mock.patch.object(
            sa, "logs_dir", return_value=PureWindowsPath("/var/tmp/state/logs")
        ):
            plist = plistlib.loads(
                sa.build_launchd_plist(
                    _WEEKLY, FAKE_PYTHON, FAKE_SCRIPT, Path("/var/tmp/state"), FAKE_PATH
                )
            )
        self.assertEqual(
            plist["StandardOutPath"], "/var/tmp/state/logs/launchd.out.log"
        )
        self.assertEqual(
            plist["StandardErrorPath"], "/var/tmp/state/logs/launchd.err.log"
        )

    def test_a_launchd_label_outside_the_safe_set_is_refused(self) -> None:
        # The label names the plist file, so a separator in it would place the file
        # outside LaunchAgents: the same set a unit name is held to.
        for label in ("", "a b", "a/b", "../../etc/x", "a\nb", "-x", ".x", ".", ".."):
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    sa.build_launchd_plist(
                        _WEEKLY, _PROGRAM, None, None, "", label=label
                    )

    def test_a_plist_path_for_a_label_outside_the_safe_set_is_refused(self) -> None:
        for label in ("", "a/b", "../../etc/x", "-x", ".x", ".", ".."):
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    sa.launchd_plist_path(Path("/opt/example/user"), label)

    def test_a_plist_path_for_a_safe_label_stays_in_launch_agents(self) -> None:
        path = sa.launchd_plist_path(Path("/opt/example/user"), "local.nightly-report")
        self.assertEqual(
            path,
            Path("/opt/example/user/Library/LaunchAgents/local.nightly-report.plist"),
        )


class LaunchdEnvironmentTests(unittest.TestCase):
    """``environment=``: further variables beside PATH, and no second source of PATH."""

    def test_no_environment_matches_the_stored_sample_plists(self) -> None:
        # The committed samples were rendered before environment= existed, so a call
        # that names no environment must still reproduce them byte for byte: the weekly
        # one with a PATH, the daily one with no EnvironmentVariables key at all.
        weekly = sa.build_launchd_plist(
            sa.WeeklySchedule(weekday="Sunday", hour=3, minute=15),
            "/usr/bin/python3",
            None,
            None,
            "/usr/local/bin:/usr/bin:/bin",
            label="weekly-backup",
            args=("/opt/example/backup.py", "--mode", "run"),
            working_directory="/opt/example",
            log_paths=(
                "/var/tmp/example-logs/weekly-backup.out.log",
                "/var/tmp/example-logs/weekly-backup.err.log",
            ),
        )
        daily = sa.build_launchd_plist(
            sa.DailySchedule(hour=2, minute=30),
            _PROGRAM,
            None,
            None,
            "",
            label="nightly-report",
            args=("--out=/var/tmp/report dir",),
        )
        samples = (("weekly/weekly-backup", weekly), ("daily/nightly-report", daily))
        for name, built in samples:
            with self.subTest(sample=name):
                self.assertEqual((_SAMPLES / f"{name}.plist").read_bytes(), built)

    def test_extra_environment_is_written_beside_path(self) -> None:
        built = sa.build_launchd_plist(
            _WEEKLY,
            _PROGRAM,
            None,
            None,
            FAKE_PATH,
            environment={"TMPDIR": "/var/tmp/scratch/tmp/", "INVENTED": "1"},
        )
        self.assertEqual(
            {"PATH": FAKE_PATH, "TMPDIR": "/var/tmp/scratch/tmp/", "INVENTED": "1"},
            plistlib.loads(built)["EnvironmentVariables"],
        )

    def test_extra_environment_is_written_alone_when_path_is_inherited(self) -> None:
        # An empty path_value means "inherit launchd's PATH", so no PATH key is written,
        # with or without further variables; writing PATH empty would blank the search.
        built = sa.build_launchd_plist(
            _WEEKLY, _PROGRAM, None, None, "", environment={"TMPDIR": "/var/tmp/s/"}
        )
        self.assertEqual(
            {"TMPDIR": "/var/tmp/s/"}, plistlib.loads(built)["EnvironmentVariables"]
        )

    def test_extra_environment_may_not_set_path(self) -> None:
        # path_value is the agent's whole PATH; a second source would silently win.
        for path_value in (FAKE_PATH, ""):
            with self.subTest(path_value=path_value):
                with self.assertRaises(ValueError) as caught:
                    sa.build_launchd_plist(
                        _WEEKLY,
                        _PROGRAM,
                        None,
                        None,
                        path_value,
                        environment={"PATH": "/elsewhere"},
                    )
                self.assertIn("path_value", str(caught.exception))

    def test_the_default_environment_cannot_be_changed_in_place(self) -> None:
        # Shared by every call, so a caller mutating it would leak into the next plist.
        signature = inspect.signature(sa.build_launchd_plist)
        default = signature.parameters["environment"].default
        with self.assertRaises(TypeError):
            default["TMPDIR"] = "/var/tmp/leak/"


class AssociatedAppsTests(unittest.TestCase):
    """`apps` names the app an agent belongs to; none writes no key at all."""

    def _plist(self, **keywords: object) -> dict[str, object]:
        data = sa.build_launchd_plist(
            sa.DailySchedule(hour=6, minute=0),
            "/usr/bin/python3",
            "/opt/tool/tool.py",
            None,
            "/usr/bin:/bin",
            **keywords,  # type: ignore[arg-type] # each test passes a valid keyword
        )
        result: dict[str, object] = plistlib.loads(data)
        return result

    def test_no_apps_writes_no_key(self) -> None:
        self.assertNotIn(sa.ASSOCIATED_KEY, self._plist())

    def test_apps_are_written_in_order(self) -> None:
        plist = self._plist(apps=("local.example.app", "local.example.other"))
        self.assertEqual(
            plist[sa.ASSOCIATED_KEY], ["local.example.app", "local.example.other"]
        )

    def test_the_entry_helper(self) -> None:
        self.assertEqual(sa.associated_entry(()), {})
        self.assertEqual(
            sa.associated_entry(("local.example.app",)),
            {"AssociatedBundleIdentifiers": ["local.example.app"]},
        )

    def test_an_empty_id_is_refused(self) -> None:
        for bad in ("", " "):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sa.associated_entry((bad,))

    def test_a_non_string_id_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            sa.associated_entry((7,))  # type: ignore[arg-type] # the wrong type is the test

    def test_a_bare_string_or_bytes_is_refused(self) -> None:
        for bad in ("local.example.app", b"local.example.app"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sa.associated_entry(bad)  # type: ignore[arg-type] # bare str/bytes is the test


class CronKeywordTests(unittest.TestCase):
    """``build_cron_line``'s keywords, and its optional script."""

    def test_a_program_alone_with_its_arguments(self) -> None:
        line = sa.build_cron_line(_WEEKLY, _PROGRAM, None, "", args=("--mode", "run"))
        self.assertEqual(line, f'45 4 * * 1 "{_PROGRAM}" --mode run')

    def test_a_working_directory_is_entered_before_the_command(self) -> None:
        line = sa.build_cron_line(
            _WEEKLY, _PROGRAM, None, FAKE_PATH, args=(), working_directory="/opt/ex"
        )
        self.assertEqual(
            line, f'45 4 * * 1 cd "/opt/ex" && PATH="{FAKE_PATH}" "{_PROGRAM}"'
        )

    def test_a_relative_working_directory_is_refused(self) -> None:
        # cd reads a leading "-" as an option; an absolute path cannot start with one.
        for directory in ("relative", "-P", ""):
            with self.subTest(directory=directory):
                with self.assertRaises(ValueError):
                    sa.build_cron_line(
                        _WEEKLY, _PROGRAM, None, "", working_directory=directory
                    )

    def test_a_line_break_in_an_argument_or_directory_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            sa.build_cron_line(_WEEKLY, _PROGRAM, None, "", args=("a\nb",))
        with self.assertRaises(ValueError):
            sa.build_cron_line(
                _WEEKLY, _PROGRAM, None, "", working_directory="/opt/a\nb"
            )


if __name__ == "__main__":
    unittest.main()

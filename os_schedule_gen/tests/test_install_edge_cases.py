#!/usr/bin/env python3
"""Edge-case regression tests for ``sched_install`` (--install / --uninstall)."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from unittest import mock

import os_schedule_gen as sa
import sched_cli
import sched_install

_PROGRAM = "/opt/example/bin/report"
_BASE = ["--name", "nightly", "--time", "02:30", "--program", _PROGRAM]
_SCHTASKS = r"C:\Windows\System32\schtasks.exe"


class _FakeRunner:
    """Records every command and returns queued or default results."""

    def __init__(
        self,
        responses: Optional[Dict[Tuple[str, ...], sched_install.CommandResult]] = None,
    ) -> None:
        self.calls: List[List[str]] = []
        self._responses = dict(responses or {})

    def __call__(self, argv: List[str]) -> sched_install.CommandResult:
        self.calls.append(list(argv))
        return self._responses.get(tuple(argv), sched_install.CommandResult(0))


class InstallEdgeCaseTests(unittest.TestCase):
    """Collision-before-mkdir, partial writes, not-found uninstall, quoting, and probes."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name)

    def _make_host(
        self,
        platform: str = "darwin",
        *,
        uid: int = 501,
        environ: Optional[Dict[str, str]] = None,
        has_systemd: bool = True,
        responses: Optional[Dict[Tuple[str, ...], sched_install.CommandResult]] = None,
    ) -> Tuple[sched_install.InstallHost, _FakeRunner]:
        runner = _FakeRunner(responses)
        host = sched_install.InstallHost(
            platform=platform,
            home=self.home,
            uid=uid,
            environ=dict(environ or {}),
            has_systemd=has_systemd,
            run_cmd=runner,
            is_file=lambda p: p == "/usr/bin/systemctl",
        )
        return host, runner

    def _run_cli(
        self, argv: List[str], *, host: sched_install.InstallHost
    ) -> Tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                args = sa.build_parser().parse_args(argv)
                code = sched_cli.run(args, today=lambda: date(2026, 1, 5), host=host)
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def test_install_checks_file_collisions_before_mkdir(self) -> None:
        host, runner = self._make_host("darwin")
        agents = self.home / "Library" / "LaunchAgents"
        agents.mkdir(parents=True)
        (agents / "nightly.plist").write_bytes(b"old")
        new_log_dir = self.home / "new_logs_dir"
        log_arg = new_log_dir.as_posix().removeprefix(new_log_dir.drive)
        code, _out, err = self._run_cli(
            [*_BASE, "--log-dir", log_arg, "--install", "--apply"], host=host
        )
        self.assertEqual(code, 1, err)
        self.assertIn("already exists", err)
        self.assertIn("nothing was written", err)
        self.assertFalse(new_log_dir.exists())
        self.assertEqual(runner.calls, [])

        # Opening a newly created parent directory can still fail cleanly (exit 2).
        fresh_home = self.home / "fresh_open_fail"
        fresh_home.mkdir()
        fresh_host = sched_install.InstallHost(
            platform="darwin",
            home=fresh_home,
            uid=501,
            environ={},
            has_systemd=False,
            run_cmd=_FakeRunner(),
        )
        with mock.patch.object(
            sched_install, "_open_dir_nofollow", side_effect=OSError("eloop-new")
        ):
            code_f, _out_f, err_f = self._run_cli(
                [*_BASE, "--install", "--apply"], host=fresh_host
            )
        self.assertEqual(code_f, 2)
        self.assertIn("eloop-new", err_f)

    def test_install_partial_write_race_reports_accurately(self) -> None:
        host, _runner = self._make_host("linux")
        calls = 0

        def second_races(_path: Path, _data: bytes, **_kwargs: object) -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise FileExistsError("raced on timer")

        with mock.patch.object(
            sched_cli, "_write_atomically", side_effect=second_races
        ):
            code, _out, err = self._run_cli([*_BASE, "--install", "--apply"], host=host)
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        self.assertNotIn("nothing was written", err)

    def test_uninstall_tolerates_not_found_and_removes_orphaned_files(self) -> None:
        # launchd exit 113 and exit 3
        for rc, stderr in ((113, "Could not find service"), (3, "No such process")):
            with self.subTest(target="launchd", rc=rc):
                launch_agents_dir = self.home / "Library" / "LaunchAgents"
                launch_agents_dir.mkdir(parents=True, exist_ok=True)
                plist = launch_agents_dir / "nightly.plist"
                plist.write_bytes(b"orphan")
                cmd = ("/bin/launchctl", "bootout", "gui/501/nightly")
                host, _runner = self._make_host(
                    "darwin",
                    responses={cmd: sched_install.CommandResult(rc, stderr=stderr)},
                )
                code, _out, err = self._run_cli(
                    ["--name", "nightly", "--uninstall", "--apply"], host=host
                )
                self.assertEqual(code, 0, err)
                self.assertFalse(plist.exists())

        # systemd not found
        unit_dir = self.home / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        svc, tmr = unit_dir / "nightly.service", unit_dir / "nightly.timer"
        svc.write_bytes(b"s")
        tmr.write_bytes(b"t")
        sys_cmd = ("/usr/bin/systemctl", "--user", "disable", "--now", "nightly.timer")
        host_sys, runner_sys = self._make_host(
            "linux",
            responses={
                sys_cmd: sched_install.CommandResult(
                    1, stderr="Unit nightly.timer does not exist."
                )
            },
        )
        code_s, _out_s, err_s = self._run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host_sys
        )
        self.assertEqual(code_s, 0, err_s)
        self.assertFalse(svc.exists())
        self.assertFalse(tmr.exists())
        self.assertEqual(len(runner_sys.calls), 2)

        # task-xml not found
        stage = self.home / ".os_schedule_gen"
        stage.mkdir(parents=True, exist_ok=True)
        xml = stage / "nightly.xml"
        xml.write_bytes(b"x")
        win_cmd = (_SCHTASKS, "/Delete", "/TN", r"\nightly", "/F")
        host_win, _runner_win = self._make_host(
            "win32",
            responses={
                win_cmd: sched_install.CommandResult(
                    1, stderr="ERROR: The system cannot find the file specified."
                )
            },
        )
        code_w, _out_w, err_w = self._run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host_win
        )
        self.assertEqual(code_w, 0, err_w)
        self.assertFalse(xml.exists())

    def test_uninstall_still_fails_on_permission_error(self) -> None:
        stage = self.home / ".os_schedule_gen"
        stage.mkdir(parents=True, exist_ok=True)
        xml = stage / "nightly.xml"
        xml.write_bytes(b"keep")
        win_cmd = (_SCHTASKS, "/Delete", "/TN", r"\nightly", "/F")
        host_win, _runner = self._make_host(
            "win32",
            responses={
                win_cmd: sched_install.CommandResult(
                    1, stderr="ERROR: Access is denied."
                )
            },
        )
        code, _out, err = self._run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host_win
        )
        self.assertEqual(code, 2)
        self.assertIn("Access is denied", err)
        self.assertTrue(xml.exists())

    def test_format_plans_use_windows_quoting_for_task_xml(self) -> None:
        spaced_home = self.home / "spaced home"
        host = sched_install.InstallHost(
            platform="win32",
            home=spaced_home,
            uid=0,
            environ={},
            has_systemd=False,
            run_cmd=_FakeRunner(),
        )
        iplan = sched_install.build_install_plan(
            "task-xml",
            "nightly",
            [("nightly.xml", b"<Task/>")],
            host,
            log_dir=None,
            force=False,
        )
        formatted_i = sched_install.format_install_plan(iplan)
        self.assertIn('"', formatted_i)
        self.assertNotIn("'", formatted_i)

        uplan = sched_install.build_uninstall_plan("task-xml", "nightly", host)
        formatted_u = sched_install.format_uninstall_plan(uplan)
        self.assertIn(f"{_SCHTASKS} /Delete /TN \\nightly /F", formatted_u)
        self.assertNotIn("'", formatted_u)

    def test_has_systemd_user_manager_probes_run_dir_and_runtime_dir(self) -> None:
        run_sys = self.home / "run_systemd"
        runtime = self.home / "runtime"
        self.assertFalse(
            sched_install.sched_hosts.has_systemd_user_manager(
                {}, systemd_run_dir=run_sys, which=lambda _n: None
            )
        )
        self.assertFalse(
            sched_install.sched_hosts.has_systemd_user_manager(
                {"XDG_RUNTIME_DIR": str(runtime)},
                systemd_run_dir=run_sys,
                which=lambda _n: "/usr/bin/systemctl",
            )
        )
        run_sys.mkdir()
        self.assertFalse(
            sched_install.sched_hosts.has_systemd_user_manager(
                {}, systemd_run_dir=run_sys, which=lambda _n: "/usr/bin/systemctl"
            )
        )
        self.assertFalse(
            sched_install.sched_hosts.has_systemd_user_manager(
                {"XDG_RUNTIME_DIR": str(runtime)},
                systemd_run_dir=run_sys,
                which=lambda _n: "/usr/bin/systemctl",
            )
        )
        (runtime / "systemd").mkdir(parents=True)
        self.assertTrue(
            sched_install.sched_hosts.has_systemd_user_manager(
                {"XDG_RUNTIME_DIR": str(runtime)},
                systemd_run_dir=run_sys,
                which=lambda _n: "/usr/bin/systemctl",
            )
        )

    def test_build_plans_refuse_bad_name_for_all_targets(self) -> None:
        host, _runner = self._make_host("darwin")
        for target in ("launchd", "systemd", "task-xml"):
            for bad_name in ("../evil", "-x", "a b", "CON"):
                with self.subTest(target=target, bad_name=bad_name):
                    with self.assertRaises(ValueError):
                        sched_install.build_install_plan(
                            target,
                            bad_name,
                            [(f"{bad_name}.out", b"x")],
                            host,
                            log_dir=None,
                            force=False,
                        )
                    with self.assertRaises(ValueError):
                        sched_install.build_uninstall_plan(target, bad_name, host)

    def test_systemd_uninstall_dbus_no_such_file_fails_and_preserves_units(
        self,
    ) -> None:
        unit_dir = self.home / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        svc, tmr = unit_dir / "nightly.service", unit_dir / "nightly.timer"
        svc.write_bytes(b"s")
        tmr.write_bytes(b"t")
        sys_cmd = ("/usr/bin/systemctl", "--user", "disable", "--now", "nightly.timer")
        host, _runner = self._make_host(
            "linux",
            responses={
                sys_cmd: sched_install.CommandResult(
                    1, stderr="Failed to connect to bus: No such file or directory"
                )
            },
        )
        code, _out, err = self._run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code, 2)
        self.assertIn("Failed to connect to bus", err)
        self.assertTrue(svc.exists())
        self.assertTrue(tmr.exists())

    def test_launchd_force_bootout_fails_on_unexpected_error(self) -> None:
        bootout = ("/bin/launchctl", "bootout", "gui/501/nightly")
        host, runner = self._make_host(
            "darwin",
            responses={
                bootout: sched_install.CommandResult(
                    1, stderr="Operation not permitted"
                )
            },
        )
        code, _out, err = self._run_cli(
            [*_BASE, "--install", "--apply", "--force"], host=host
        )
        self.assertEqual(code, 2)
        self.assertIn("Operation not permitted", err)
        self.assertEqual(runner.calls, [list(bootout)])

    def test_launchd_force_bootout_polls_until_absent_then_bootstraps(self) -> None:
        bootout = ("/bin/launchctl", "bootout", "gui/501/nightly")
        probe = ("/bin/launchctl", "print", "gui/501/nightly")
        plist = self.home / "Library" / "LaunchAgents" / "nightly.plist"
        bootstrap = ("/bin/launchctl", "bootstrap", "gui/501", str(plist))
        absent = sched_install.CommandResult(113, stderr="Could not find service")
        ok = sched_install.CommandResult(0)

        for probe_seq, expected_sleeps, expected_probes in (
            ([absent], [], 1),
            ([ok, ok, absent], [0.05, 0.1], 3),
        ):
            with self.subTest(expected_probes=expected_probes):
                sleeps: List[float] = []
                now = [0.0]
                calls: List[List[str]] = []
                results = iter(probe_seq)

                def run_cmd(argv: List[str]) -> sched_install.CommandResult:
                    calls.append(list(argv))
                    return next(results) if tuple(argv) == probe else ok

                def advance(sec: float) -> None:
                    sleeps.append(sec)
                    now[0] += sec

                base_host, _ = self._make_host("darwin", has_systemd=False)
                host = dataclasses.replace(
                    base_host, run_cmd=run_cmd, sleep=advance, clock=lambda: now[0]
                )
                code, _out, err = self._run_cli(
                    [*_BASE, "--install", "--apply", "--force"], host=host
                )
                self.assertEqual(code, 0, err)
                self.assertEqual(sleeps, expected_sleeps)
                self.assertEqual(
                    calls,
                    [list(bootout), *[list(probe)] * expected_probes, list(bootstrap)],
                )

    def test_launchd_force_bootout_teardown_timeout_and_probe_errors(self) -> None:
        probe = ("/bin/launchctl", "print", "gui/501/nightly")
        now, sleeps, calls = [0.0], [], []

        def always_loaded(argv: List[str]) -> sched_install.CommandResult:
            calls.append(list(argv))
            return sched_install.CommandResult(0)

        def advance(sec: float) -> None:
            sleeps.append(sec)
            now[0] += sec

        base_host, _ = self._make_host("darwin", has_systemd=False)
        host_t = dataclasses.replace(
            base_host, run_cmd=always_loaded, sleep=advance, clock=lambda: now[0]
        )
        code_t, _out_t, err_t = self._run_cli(
            [*_BASE, "--install", "--apply", "--force"], host=host_t
        )
        self.assertEqual(code_t, 2)
        self.assertIn("timed out", err_t)
        self.assertTrue(sleeps)
        self.assertFalse(any("bootstrap" in c for c in calls))

        host_e, runner_e = self._make_host(
            "darwin",
            responses={probe: sched_install.CommandResult(1, stderr="bad state")},
        )
        code_e, _out_e, err_e = self._run_cli(
            [*_BASE, "--install", "--apply", "--force"], host=host_e
        )
        self.assertEqual(code_e, 2)
        self.assertIn("bad state", err_e)
        self.assertFalse(any("bootstrap" in c for c in runner_e.calls))

        def probe_oserror(argv: List[str]) -> sched_install.CommandResult:
            if tuple(argv) == probe:
                raise OSError("probe boom")
            return sched_install.CommandResult(0)

        host_o = dataclasses.replace(base_host, run_cmd=probe_oserror)
        code_o, _out_o, err_o = self._run_cli(
            [*_BASE, "--install", "--apply", "--force"], host=host_o
        )
        self.assertEqual(code_o, 2)
        self.assertIn("probe boom", err_o)

    def test_fresh_install_rolls_back_on_failure_while_force_keeps_files(self) -> None:
        unit_dir = self.home / ".config" / "systemd" / "user"
        svc, tmr = unit_dir / "nightly.service", unit_dir / "nightly.timer"
        enable = ("/usr/bin/systemctl", "--user", "enable", "--now", "nightly.timer")

        # Fresh install: registration command fails -> newly written units are removed.
        host_fresh, _r1 = self._make_host(
            "linux",
            responses={enable: sched_install.CommandResult(1, stderr="enable failed")},
        )
        code1, _out1, err1 = self._run_cli(
            [*_BASE, "--install", "--apply"], host=host_fresh
        )
        self.assertEqual(code1, 2)
        self.assertIn("enable failed", err1)
        self.assertFalse(svc.exists())
        self.assertFalse(tmr.exists())

        # Fresh install: mid-write OSError -> earlier newly written unit is removed.
        real_write = sched_cli._write_atomically
        write_calls = 0

        def fail_second(path: Path, data: bytes, **kwargs: object) -> None:
            nonlocal write_calls
            write_calls += 1
            if write_calls == 2:
                raise OSError("disk full on timer")
            real_write(path, data, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(sched_cli, "_write_atomically", side_effect=fail_second):
            code2, _out2, err2 = self._run_cli(
                [*_BASE, "--install", "--apply"], host=host_fresh
            )
        self.assertEqual(code2, 2)
        self.assertIn("disk full on timer", err2)
        self.assertFalse(svc.exists())
        self.assertFalse(tmr.exists())

        # --force install: registration command fails -> files are kept.
        code3, _out3, err3 = self._run_cli(
            [*_BASE, "--install", "--apply", "--force"], host=host_fresh
        )
        self.assertEqual(code3, 2)
        self.assertIn("enable failed", err3)
        self.assertTrue(svc.exists())
        self.assertTrue(tmr.exists())

        # POSIX dir_fd rollback path unlinks via dir_fd and closes the handle.
        unlinked: List[Tuple[str, int]] = []
        closed: List[int] = []
        with (
            mock.patch.object(
                sched_install.sched_hosts.os,
                "unlink",
                side_effect=lambda name, *, dir_fd: unlinked.append((name, dir_fd)),
            ),
            mock.patch.object(
                sched_install.sched_hosts.os, "close", side_effect=closed.append
            ),
        ):
            sched_install.sched_hosts.rollback_created_files([svc], lambda _p: 42)
        self.assertEqual(unlinked, [("nightly.service", 42)])
        self.assertEqual(closed, [42])


if __name__ == "__main__":
    unittest.main()

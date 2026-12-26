#!/usr/bin/env python3
"""Host-isolated tests for ``--install``, ``--uninstall``, and ``--apply``."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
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
_SYSTEMCTL = "/usr/bin/systemctl"
_SCHTASKS = r"C:\Windows\System32\schtasks.exe"


def _posix_absolute(path: Path) -> str:
    """*path* as launchd needs it: a leading slash, so without the drive Windows adds."""
    return path.as_posix().removeprefix(path.drive)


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


class InstallTestCase(unittest.TestCase):
    """Per-test temporary home directory and injectable InstallHost."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name)

    def make_host(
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

    def run_cli(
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


class InstallPlanAndApplyTests(InstallTestCase):
    """Dry-run plans and applied installs across launchd, systemd, and Task Scheduler."""

    def test_launchd_dry_run_prints_plan_without_touching_disk_or_host(self) -> None:
        host, runner = self.make_host("darwin")
        log_dir = _posix_absolute(self.home / "logs")
        code, out, err = self.run_cli(
            [*_BASE, "--log-dir", log_dir, "--install"], host=host
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(runner.calls, [])
        self.assertFalse((self.home / "Library").exists())
        self.assertFalse((self.home / "logs").exists())
        self.assertIn("Dry run (--install, target: launchd)", out)
        self.assertIn(str(Path(log_dir)), out)
        self.assertIn("nightly.plist", out)
        self.assertIn("/bin/launchctl bootstrap gui/501", out)

    def test_launchd_apply_creates_dirs_writes_plist_and_bootstraps(self) -> None:
        host, runner = self.make_host("darwin")
        log_dir = self.home / "logs"
        code, out, err = self.run_cli(
            [
                *_BASE,
                "--log-dir",
                _posix_absolute(log_dir),
                "--install",
                "--apply",
            ],
            host=host,
        )
        self.assertEqual(code, 0, err)
        plist = self.home / "Library" / "LaunchAgents" / "nightly.plist"
        self.assertTrue(plist.is_file())
        self.assertTrue(log_dir.is_dir())
        self.assertEqual(
            runner.calls, [["/bin/launchctl", "bootstrap", "gui/501", str(plist)]]
        )
        self.assertIn(str(plist), out)

    def test_launchd_apply_refuses_existing_without_force_and_replaces_with_force(
        self,
    ) -> None:
        host, runner = self.make_host("darwin")
        launch_agents_dir = self.home / "Library" / "LaunchAgents"
        launch_agents_dir.mkdir(parents=True)
        plist = launch_agents_dir / "nightly.plist"
        plist.write_bytes(b"old")

        code, out, err = self.run_cli([*_BASE, "--install", "--apply"], host=host)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("already exists", err)
        self.assertEqual(runner.calls, [])
        self.assertEqual(plist.read_bytes(), b"old")

        bootout_cmd = ("/bin/launchctl", "bootout", "gui/501/nightly")
        host2, runner2 = self.make_host(
            "darwin",
            responses={
                bootout_cmd: sched_install.CommandResult(3, stderr="not loaded")
            },
        )
        code2, _out2, err2 = self.run_cli(
            [*_BASE, "--install", "--apply", "--force"], host=host2
        )
        self.assertEqual(code2, 0, err2)
        self.assertEqual(
            runner2.calls,
            [
                ["/bin/launchctl", "bootout", "gui/501/nightly"],
                ["/bin/launchctl", "bootstrap", "gui/501", str(plist)],
            ],
        )
        self.assertNotEqual(plist.read_bytes(), b"old")

    def test_systemd_dry_run_and_apply_honor_xdg_config_home(self) -> None:
        xdg = self.home / "xdg"
        host, runner = self.make_host("linux", environ={"XDG_CONFIG_HOME": str(xdg)})
        argv = [*_BASE, "--install"]
        code, out, err = self.run_cli(argv, host=host)
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run (--install, target: systemd)", out)
        self.assertIn("/usr/bin/systemctl --user daemon-reload", out)
        self.assertIn("/usr/bin/systemctl --user enable --now nightly.timer", out)
        self.assertEqual(runner.calls, [])

        code2, _out2, err2 = self.run_cli([*argv, "--apply"], host=host)
        self.assertEqual(code2, 0, err2)
        unit_dir = xdg / "systemd" / "user"
        self.assertTrue((unit_dir / "nightly.service").is_file())
        self.assertTrue((unit_dir / "nightly.timer").is_file())
        self.assertEqual(
            runner.calls,
            [
                ["/usr/bin/systemctl", "--user", "daemon-reload"],
                ["/usr/bin/systemctl", "--user", "enable", "--now", "nightly.timer"],
            ],
        )

    def test_task_xml_dry_run_and_apply_with_and_without_force(self) -> None:
        host, runner = self.make_host("win32")
        argv = [
            "--name", "nightly", "--time", "02:30",
            "--program", r"C:\Python312\python.exe",
            "--start-date", "2026-01-05", "--install",
        ]  # fmt: skip
        code, out, err = self.run_cli(argv, host=host)
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run (--install, target: task-xml)", out)
        self.assertIn(r"C:\Windows\System32\schtasks.exe /Create /TN", out)
        self.assertEqual(runner.calls, [])

        code2, _out2, err2 = self.run_cli([*argv, "--apply"], host=host)
        self.assertEqual(code2, 0, err2)
        xml_path = self.home / ".os_schedule_gen" / "nightly.xml"
        self.assertTrue(xml_path.is_file())
        self.assertEqual(
            runner.calls,
            [[_SCHTASKS, "/Create", "/TN", r"\nightly", "/XML", str(xml_path)]],
        )

        host3, runner3 = self.make_host("win32")
        code3, _out3, err3 = self.run_cli([*argv, "--apply", "--force"], host=host3)
        self.assertEqual(code3, 0, err3)
        self.assertEqual(
            runner3.calls,
            [[_SCHTASKS, "/Create", "/TN", r"\nightly", "/XML", str(xml_path), "/F"]],
        )

    def test_install_explicit_target_overrides_host_platform(self) -> None:
        host, _runner = self.make_host("darwin")
        code, out, err = self.run_cli(
            [*_BASE, "--target", "systemd", "--install"], host=host
        )
        self.assertEqual(code, 0, err)
        self.assertIn("target: systemd", out)


class UninstallPlanAndApplyTests(InstallTestCase):
    """Symmetric teardown across launchd, systemd, and Task Scheduler."""

    def test_launchd_uninstall_dry_run_and_apply(self) -> None:
        host, runner = self.make_host("darwin")
        launch_agents_dir = self.home / "Library" / "LaunchAgents"
        launch_agents_dir.mkdir(parents=True)
        plist = launch_agents_dir / "nightly.plist"
        plist.write_bytes(b"plist")

        code, out, err = self.run_cli(["--name", "nightly", "--uninstall"], host=host)
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run (--uninstall, target: launchd)", out)
        self.assertIn("/bin/launchctl bootout gui/501/nightly", out)
        self.assertIn(str(plist), out)
        self.assertTrue(plist.is_file())
        self.assertEqual(runner.calls, [])

        code2, out2, err2 = self.run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code2, 0, err2)
        self.assertFalse(plist.exists())
        self.assertEqual(
            runner.calls, [["/bin/launchctl", "bootout", "gui/501/nightly"]]
        )
        self.assertIn(str(plist), out2)

    def test_systemd_uninstall_dry_run_and_apply(self) -> None:
        host, runner = self.make_host("linux")
        unit_dir = self.home / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True)
        service, timer = unit_dir / "nightly.service", unit_dir / "nightly.timer"
        service.write_bytes(b"s")
        timer.write_bytes(b"t")

        code, out, err = self.run_cli(["--name", "nightly", "--uninstall"], host=host)
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run (--uninstall, target: systemd)", out)
        self.assertIn("/usr/bin/systemctl --user disable --now nightly.timer", out)
        self.assertIn("/usr/bin/systemctl --user daemon-reload", out)
        self.assertEqual(runner.calls, [])

        code2, _out2, err2 = self.run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code2, 0, err2)
        self.assertFalse(service.exists())
        self.assertFalse(timer.exists())
        self.assertEqual(
            runner.calls,
            [
                ["/usr/bin/systemctl", "--user", "disable", "--now", "nightly.timer"],
                ["/usr/bin/systemctl", "--user", "daemon-reload"],
            ],
        )

    def test_task_xml_uninstall_dry_run_and_apply_even_when_file_missing(self) -> None:
        host, runner = self.make_host("win32")
        code, out, err = self.run_cli(["--name", "nightly", "--uninstall"], host=host)
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run (--uninstall, target: task-xml)", out)
        self.assertIn(r"C:\Windows\System32\schtasks.exe /Delete /TN", out)

        code2, _out2, err2 = self.run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code2, 0, err2)
        self.assertEqual(
            runner.calls, [[_SCHTASKS, "/Delete", "/TN", r"\nightly", "/F"]]
        )


class InstallRefusalAndErrorTests(InstallTestCase):
    """Validation refusals, cron emit-only refusal, and OS command / IO errors."""

    def test_cron_refused_for_install_and_uninstall(self) -> None:
        host, _runner = self.make_host("linux", has_systemd=False)
        code, _out, err = self.run_cli([*_BASE, "--install"], host=host)
        self.assertEqual(code, 2)
        self.assertIn("cron", err)

        code2, _out2, err2 = self.run_cli(
            ["--name", "nightly", "--target", "cron", "--uninstall"], host=host
        )
        self.assertEqual(code2, 2)
        self.assertIn("cron", err2)

    def test_multiple_targets_refused_for_install_and_uninstall(self) -> None:
        host, _runner = self.make_host("darwin")
        code, _out, err = self.run_cli(
            [*_BASE, "--target", "launchd", "--target", "systemd", "--install"],
            host=host,
        )
        self.assertEqual(code, 2)
        self.assertIn("--target", err)

    def test_apply_without_install_or_uninstall_is_refused(self) -> None:
        host, _runner = self.make_host("darwin")
        code, _out, err = self.run_cli([*_BASE, "--stdout", "--apply"], host=host)
        self.assertEqual(code, 2)
        self.assertIn("--apply", err)

    def test_missing_program_refused_for_install_and_output_modes(self) -> None:
        host, _runner = self.make_host("darwin")
        code, _out, err = self.run_cli(
            ["--name", "nightly", "--time", "02:30", "--install"], host=host
        )
        self.assertEqual(code, 2)
        self.assertIn("--program", err)

    def test_install_command_failure_returns_exit_two(self) -> None:
        plist = self.home / "Library" / "LaunchAgents" / "nightly.plist"
        cmd = ("/bin/launchctl", "bootstrap", "gui/501", str(plist))
        host, _runner = self.make_host(
            "darwin",
            responses={cmd: sched_install.CommandResult(5, stderr="bootstrap failed")},
        )
        code, _out, err = self.run_cli([*_BASE, "--install", "--apply"], host=host)
        self.assertEqual(code, 2)
        self.assertIn("bootstrap failed", err)

    def test_install_mkdir_and_write_errors_return_exit_two(self) -> None:
        host, _runner = self.make_host("darwin")
        with mock.patch.object(Path, "mkdir", side_effect=OSError("no perms")):
            code, _out, err = self.run_cli([*_BASE, "--install", "--apply"], host=host)
        self.assertEqual(code, 2)
        self.assertIn("no perms", err)

        with mock.patch.object(
            sched_cli, "_write_atomically", side_effect=OSError("disk full")
        ):
            code2, _out2, err2 = self.run_cli(
                [*_BASE, "--install", "--apply"], host=host
            )
        self.assertEqual(code2, 2)
        self.assertIn("disk full", err2)

    def test_uninstall_command_and_unlink_errors_return_exit_two(self) -> None:
        cmd = ("/bin/launchctl", "bootout", "gui/501/nightly")
        host, _runner = self.make_host(
            "darwin",
            responses={cmd: sched_install.CommandResult(1, stderr="bootout error")},
        )
        code, _out, err = self.run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code, 2)
        self.assertIn("bootout error", err)

        host2, _runner2 = self.make_host("darwin")
        launch_agents_dir = self.home / "Library" / "LaunchAgents"
        launch_agents_dir.mkdir(parents=True)
        (launch_agents_dir / "nightly.plist").write_bytes(b"plist")
        with mock.patch.object(os, "unlink", side_effect=OSError("busy")):
            code2, _out2, err2 = self.run_cli(
                ["--name", "nightly", "--uninstall", "--apply"], host=host2
            )
        self.assertEqual(code2, 2)
        self.assertIn("busy", err2)

    def test_systemd_uninstall_post_command_failure_returns_exit_two(self) -> None:
        reload_cmd = ("/usr/bin/systemctl", "--user", "daemon-reload")
        host, _runner = self.make_host(
            "linux",
            responses={
                reload_cmd: sched_install.CommandResult(1, stderr="reload failed")
            },
        )
        code, _out, err = self.run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code, 2)
        self.assertIn("reload failed", err)

    def test_subprocess_oserror_and_timeout_return_exit_two(self) -> None:
        def raise_fnf(_argv: List[str]) -> sched_install.CommandResult:
            raise FileNotFoundError("launchctl not found")

        def raise_timeout(argv: List[str]) -> sched_install.CommandResult:
            raise subprocess.TimeoutExpired(argv, 30)

        for err_fn, needle in (
            (raise_fnf, "launchctl not found"),
            (raise_timeout, "timed out"),
        ):
            host = sched_install.InstallHost(
                platform="darwin",
                home=self.home,
                uid=501,
                environ={},
                has_systemd=False,
                run_cmd=err_fn,
            )
            code, _out, err = self.run_cli(
                ["--name", "nightly", "--uninstall", "--apply"], host=host
            )
            self.assertEqual(code, 2)
            self.assertIn(needle, err)

    def test_symlinked_dirs_and_race_file_exists_handled_safely(self) -> None:
        real_dir = self.home / "real_agents"
        real_dir.mkdir()
        lib = self.home / "Library"
        lib.mkdir()
        agents = lib / "LaunchAgents"
        os.symlink(real_dir, agents)

        host, runner = self.make_host("darwin")
        code, _out, err = self.run_cli([*_BASE, "--install", "--apply"], host=host)
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)
        self.assertEqual(runner.calls, [])

        code_u, _out_u, err_u = self.run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code_u, 2)
        self.assertIn("symlinked", err_u)
        self.assertEqual(runner.calls, [])

        # Replace symlink with a real dir and verify race FileExistsError -> exit 1.
        agents.unlink()
        agents.mkdir()
        with mock.patch.object(
            sched_cli, "_write_atomically", side_effect=FileExistsError("raced")
        ):
            code_r, _out_r, err_r = self.run_cli(
                [*_BASE, "--install", "--apply"], host=host
            )
        self.assertEqual(code_r, 1)
        self.assertIn("already exists", err_r)

        # Open dir failure on install and uninstall -> exit 2.
        with mock.patch.object(
            sched_install, "_open_dir_nofollow", side_effect=OSError("eloop")
        ):
            code_o, _out_o, err_o = self.run_cli(
                [*_BASE, "--install", "--apply"], host=host
            )
            self.assertEqual(code_o, 2)
            self.assertIn("eloop", err_o)
            code_ou, _out_ou, err_ou = self.run_cli(
                ["--name", "nightly", "--uninstall", "--apply"], host=host
            )
            self.assertEqual(code_ou, 2)
            self.assertIn("eloop", err_ou)

        # Uninstall when file missing inside an existing dir -> exit 0.
        code_ok, _out_ok, err_ok = self.run_cli(
            ["--name", "nightly", "--uninstall", "--apply"], host=host
        )
        self.assertEqual(code_ok, 0, err_ok)


if __name__ == "__main__":
    unittest.main()

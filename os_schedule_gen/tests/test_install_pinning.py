#!/usr/bin/env python3
"""Tests for pinned systemctl and schtasks binary resolution in ``sched_install``."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import os_schedule_gen as sa
import sched_cli
import sched_install

_PROGRAM = "/opt/example/bin/report"
_BASE = ["--name", "nightly", "--time", "02:30", "--program", _PROGRAM]


class _FakeRunner:
    """Records every invoked argv and returns exit 0."""

    def __init__(self) -> None:
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> sched_install.CommandResult:
        self.calls.append(list(argv))
        return sched_install.CommandResult(0)


class BinaryPinningTests(unittest.TestCase):
    """Verify systemctl and schtasks are pinned to absolute OS paths or refused."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home = Path(holder.name)

    def _run(
        self,
        argv: List[str],
        *,
        platform: str,
        environ: Optional[Dict[str, str]] = None,
        is_file: Optional[Callable[[str], bool]] = None,
    ) -> Tuple[int, str, str, List[List[str]]]:
        runner = _FakeRunner()
        host = sched_install.InstallHost(
            platform=platform,
            home=self.home,
            uid=501,
            environ=dict(environ or {}),
            has_systemd=True,
            run_cmd=runner,
            is_file=os.path.isfile if is_file is None else is_file,
        )
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = sa.build_parser().parse_args(argv)
            code = sched_cli.run(args, today=lambda: date(2026, 1, 5), host=host)
        return code, out.getvalue(), err.getvalue(), runner.calls

    def test_systemctl_resolves_usr_bin_then_bin_and_refuses_when_absent(self) -> None:
        code_u, _o, err_u, calls_u = self._run(
            [*_BASE, "--install", "--apply"],
            platform="linux",
            is_file=lambda p: p == "/usr/bin/systemctl",
        )
        self.assertEqual(code_u, 0, err_u)
        self.assertEqual(calls_u[0][0], "/usr/bin/systemctl")

        code_b, _o, err_b, calls_b = self._run(
            [*_BASE, "--install", "--apply", "--force"],
            platform="linux",
            is_file=lambda p: p == "/bin/systemctl",
        )
        self.assertEqual(code_b, 0, err_b)
        self.assertEqual(calls_b[0][0], "/bin/systemctl")

        for mode in (
            [*_BASE, "--install"],
            ["--name", "nightly", "--uninstall"],
        ):
            with self.subTest(mode=mode):
                code_m, _o, err_m, calls_m = self._run(
                    mode, platform="linux", is_file=lambda _p: False
                )
                self.assertEqual(code_m, 2)
                self.assertIn("systemctl", err_m)
                self.assertEqual(calls_m, [])

    def test_schtasks_pins_systemroot_and_refuses_bad_systemroot(self) -> None:
        win_args = [
            "--name",
            "nightly",
            "--time",
            "02:30",
            "--program",
            r"C:\Python312\python.exe",
            "--start-date",
            "2026-01-05",
            "--install",
            "--apply",
        ]
        code, _o, err, calls = self._run(
            win_args, platform="win32", environ={"SystemRoot": r"D:\Windows"}
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls[0][0], r"D:\Windows\System32\schtasks.exe")

        code_u, _o, err_u, calls_u = self._run(
            ["--name", "nightly", "--uninstall", "--apply"],
            platform="win32",
            environ={"SYSTEMROOT": r"E:\WinNT"},
        )
        self.assertEqual(code_u, 0, err_u)
        self.assertEqual(calls_u[0][0], r"E:\WinNT\System32\schtasks.exe")

        for bad_root in (
            r"relative\win",
            r"\\attacker\share",
            r"\\?\C:\Windows",
            r"\Windows",
            r"C:relative",
            "C:\\Win\nbad",
            "C:\\Win\tbad",
            "C:\\Win\x7fbad",
            r"C:\Windows\..\Evil",
            "C:/Windows/../Evil",
            r"É:\Windows",
        ):
            with self.subTest(bad_root=bad_root):
                code_b, _o, err_b, calls_b = self._run(
                    win_args, platform="win32", environ={"SystemRoot": bad_root}
                )
                self.assertEqual(code_b, 2)
                self.assertIn("SystemRoot", err_b)
                self.assertEqual(calls_b, [])

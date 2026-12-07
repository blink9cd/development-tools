#!/usr/bin/env python3
"""Install and status through the CLI around the Toolkit Launcher.

For install, the launcher's client is a copy planted in the fake host's script checkout, so
install finds it exactly as it would in the workspace; its ``locate`` is a FakeRunner route.
launchctl is always a fake, so nothing here reaches the installed app or launchd.
"""

from __future__ import annotations

import plistlib
import unittest
from collections.abc import Sequence

import _cli_case as cc
import _fixtures as fx
import _launcher_fixtures as lf

import backup_launchd
import backup_proc
import launchd_agent


class LauncherInstallTests(cc.CliCase):
    def setUp(self) -> None:
        super().setUp()
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        self.enterContext(lf.fresh_client_import())
        # The fake host's script sits in tmp/tools/git_workspace_backup: make tmp/tools a
        # checkout holding the client, and point the seam's location into it.
        self.enterContext(lf.point_at(lf.plant_client(self.script.parent.parent)))
        self.locate_answer = (0, f"{lf.FIXTURE_LAUNCHER}\n", "")
        self.locate_calls: list[list[str]] = []

    def fake_runner(
        self,
        *,
        memory_fails: bool = False,
        real: backup_proc.RunCmd = backup_proc.run_cmd,
    ) -> fx.FakeRunner:
        runner = super().fake_runner(memory_fails=memory_fails, real=real)
        runner.routes["stable_launcher.py"] = self._locate
        return runner

    def _locate(self, argv: Sequence[str]) -> "tuple[int, str, str]":
        self.locate_calls.append(list(argv))
        return self.locate_answer

    def test_a_healthy_launcher_installs_the_launcher_form(self) -> None:
        self.launchctl.prints = [launchd_agent.PRINT_ABSENT_RC, 0]
        self.assertEqual(self.main("--mode", "install"), 0, self.err.getvalue())
        plist = plistlib.loads(backup_launchd.plist_path(self.tree.home).read_bytes())
        self.assertEqual(
            plist["ProgramArguments"],
            [
                lf.FIXTURE_LAUNCHER,
                "--python",
                cc.FIXTURE_PYTHON,
                "--script",
                str(self.script),
                "--",
                *backup_launchd.AGENT_ARGS,
                "--destination",
                str(self.destination),
            ],
        )
        self.assertEqual(plist["WorkingDirectory"], str(self.script.parent))
        self.assertEqual(
            [call[2:] for call in self.locate_calls],
            [["locate", "--python", cc.FIXTURE_PYTHON, "--script", str(self.script)]],
        )

    def test_an_unhealthy_launcher_refuses_install_before_anything_is_written(
        self,
    ) -> None:
        self.locate_answer = (2, "", "ERROR: Toolkit Launcher is not installed\n")
        for dry_run in ((), ("--dry-run",)):
            with self.subTest(dry_run):
                self.assertEqual(self.main("--mode", "install", *dry_run), 2)
                self.assert_one_error_line(
                    "Toolkit Launcher is present but not healthy (locate exited 2: "
                    "Toolkit Launcher is not installed); run "
                    "utilities/stable_launcher/stable_launcher.py install"
                )
        self.assertFalse(backup_launchd.plist_path(self.tree.home).exists())
        self.assertEqual(self.launchctl.argvs, [])


class LwcrStatusTests(cc.CliCase):
    def test_status_names_a_cdhash_lwcr_and_needs_attention(self) -> None:
        self.write_plist()
        self.assertEqual(self.main("--mode", "run"), 0)
        self.assertEqual(self.main("--mode", "status"), 0)
        self.launchctl.print_stdout = lf.CDHASH_PRINT
        self.assertEqual(self.main("--mode", "status"), 1)
        self.assertIn(launchd_agent.LWCR_CDHASH_REASON, self.err.getvalue())


if __name__ == "__main__":
    unittest.main()

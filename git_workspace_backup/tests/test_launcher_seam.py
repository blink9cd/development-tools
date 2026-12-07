#!/usr/bin/env python3
"""The Toolkit Launcher seam: where the client is found, and what install resolves through it.

The client is imported only by location, from the checkout holding the script, so an export,
which ships no launcher, keeps the direct form. Every checkout here is a temporary folder
holding a copy of this tree's client; the launcher CLI is never run: ``locate`` is answered by
a fake run.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

import _fixtures as fx
import _launcher_fixtures as lf

import backup_agent_args
import backup_launchd
import backup_launcher
import os_schedule_gen
from backup_agent_args import AgentArgsError
from backup_checkout import Refused

PYTHON = "/opt/fixture-venv/bin/python"


class LocateRoute:
    """A RunCmd answering every call with one fixed result, recording each argv."""

    def __init__(self, answer: "tuple[int, str, str]") -> None:
        self.answer = answer
        self.calls: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], cwd: "Path | None", timeout: float
    ) -> "tuple[int, str, str]":
        self.calls.append(list(argv))
        return self.answer


class SeamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(lf.fresh_client_import())

    def test_the_root_is_the_monorepo_layout_under_a_git_marker(self) -> None:
        primary, worktree, bare = self.tmp / "p", self.tmp / "w", self.tmp / "b"
        (primary / ".git").mkdir(parents=True)
        worktree.mkdir()
        (worktree / ".git").write_text(
            "gitdir: elsewhere\n", encoding="utf-8", newline="\n"
        )
        self.assertEqual(
            backup_launcher.launcher_root(lf.location_in(primary)), primary
        )
        self.assertEqual(
            backup_launcher.launcher_root(lf.location_in(worktree)), worktree
        )
        self.assertIsNone(backup_launcher.launcher_root(lf.location_in(bare)))
        self.assertIsNone(backup_launcher.launcher_root(Path("/backup_launcher.py")))

    def test_no_checkout_and_a_checkout_without_the_client_load_nothing(self) -> None:
        with lf.point_at(self.tmp):
            self.assertIsNone(backup_launcher.load_launcher_client())
            (self.tmp / ".git").mkdir()
            self.assertIsNone(backup_launcher.load_launcher_client())

    def test_an_export_shaped_clone_loads_no_client_even_under_a_planted_one(
        self,
    ) -> None:
        # The export's layout: the tool folder directly under a clone root that has no
        # utilities/. A launcher planted ABOVE the clone must never be imported.
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        lf.plant_client(self.tmp)
        clone = self.tmp / "development-tools"
        (clone / ".git").mkdir(parents=True)
        tool = clone / "git_workspace_backup"
        location = tool / "src" / "backup_launcher.py"
        self.enterContext(mock.patch.object(backup_launcher, "_LOCATION", location))
        self.assert_nothing_loaded()
        run = LocateRoute((0, f"{lf.FIXTURE_LAUNCHER}\n", ""))
        resolved = backup_launcher.resolve_launcher(
            PYTHON, tool / "git_workspace_backup.py", run=run, platform="darwin"
        )
        self.assertIsNone(resolved)
        self.assertEqual(run.calls, [])

    def test_a_checkout_planted_above_a_copy_with_no_git_is_never_used(self) -> None:
        # A copy that is no checkout (a downloaded zip of the export, say) holds no .git,
        # and a .git plus a client in the folder above it is not its checkout.
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        lf.plant_client(self.tmp)
        self.enterContext(lf.point_at(self.tmp / "copy"))
        self.assert_nothing_loaded()

    def test_a_copy_under_other_folder_names_is_never_a_root(self) -> None:
        # The folder as many levels up as the layout has parts holds .git and a client,
        # but the copy's own folders are not the monorepo's.
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        lf.plant_client(self.tmp)
        location = self.tmp.joinpath("a", "b", "c", "src", "backup_launcher.py")
        self.enterContext(mock.patch.object(backup_launcher, "_LOCATION", location))
        self.assert_nothing_loaded()

    def test_a_checkout_holding_the_client_loads_that_copy(self) -> None:
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        for name, marker_is_file in (("primary", False), ("worktree", True)):
            with self.subTest(name), lf.fresh_client_import():
                root = lf.plant_client(self.tmp / name)
                if marker_is_file:
                    (root / ".git").rmdir()
                    (root / ".git").write_text(
                        "gitdir: elsewhere\n", encoding="utf-8", newline="\n"
                    )
                with lf.point_at(root):
                    client = backup_launcher.load_launcher_client()
                assert client is not None
                expected = root / backup_launcher.CLIENT_FOLDER / "launcher_client.py"
                self.assertEqual(Path(str(client.__file__)).resolve(), expected)

    def assert_nothing_loaded(self) -> None:
        """The seam finds no client, and nothing named launcher_client is imported."""
        self.assertIsNone(backup_launcher.load_launcher_client())
        self.assertNotIn(backup_launcher.CLIENT_MODULE, sys.modules)

    def test_the_script_string_is_the_checkout_root_and_entry_through_a_symlink(
        self,
    ) -> None:
        # Q3: what install passes as the script must be exactly what the launcher allowlists,
        # str(<git's toplevel> / entry), even when the checkout is reached by a symlink.
        with fx.isolated_git_env():
            real = fx.make_repo(self.tmp)
            script = real / lf.ENTRY
            script.parent.mkdir(parents=True)
            script.write_text("", encoding="utf-8", newline="\n")
            link = self.tmp / "linked-checkout"
            os.symlink(real, link)
            toplevel = fx.git(link, "rev-parse", "--show-toplevel").strip()
        passed = backup_launcher.agent_script(str(link / lf.ENTRY))
        self.assertEqual(str(passed), str(Path(toplevel) / lf.ENTRY))


class ResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(lf.fresh_client_import())
        self.root = lf.plant_client(tmp / "kit")
        self.enterContext(lf.point_at(self.root))
        self.script = self.root / lf.ENTRY

    def resolve(self, run: LocateRoute, platform: str = "darwin") -> "str | None":
        return backup_launcher.resolve_launcher(
            PYTHON, self.script, run=run, platform=platform
        )

    def test_a_healthy_launcher_is_located_with_the_exact_strings(self) -> None:
        run = LocateRoute((0, f"{lf.FIXTURE_LAUNCHER}\n", ""))
        self.assertEqual(self.resolve(run), lf.FIXTURE_LAUNCHER)
        cli = self.root / "utilities" / "stable_launcher" / "stable_launcher.py"
        self.assertEqual(
            run.calls,
            [
                [
                    PYTHON,
                    str(cli),
                    "locate",
                    "--python",
                    PYTHON,
                    "--script",
                    str(self.script),
                ]
            ],
        )

    def test_an_unhealthy_launcher_refuses_with_the_reinstall_line(self) -> None:
        run = LocateRoute(
            (2, "", "ERROR: the launcher's own signature does not verify\n")
        )
        with self.assertRaises(Refused) as caught:
            self.resolve(run)
        self.assertEqual(
            str(caught.exception),
            "Toolkit Launcher is present but not healthy (locate exited 2: the "
            "launcher's own signature does not verify); run "
            "utilities/stable_launcher/stable_launcher.py install",
        )

    def test_an_allowlist_refusal_names_the_rerun_not_a_reinstall(self) -> None:
        # A python3 spelling or a script outside the launcher's checkout: reinstalling the
        # launcher changes nothing, so the line names the re-run that can.
        run = LocateRoute(
            (2, "", f"ERROR: not in the launcher's allowlist: {PYTHON}3\n")
        )
        with self.assertRaises(Refused) as caught:
            self.resolve(run)
        self.assertEqual(
            str(caught.exception),
            "Toolkit Launcher is present but not healthy (locate exited 2: not in the "
            f"launcher's allowlist: {PYTHON}3); re-run with the virtual environment's "
            "bin/python, from the checkout the launcher was installed from",
        )

    def test_no_cli_or_another_platform_is_the_direct_form_unasked(self) -> None:
        run = LocateRoute((0, f"{lf.FIXTURE_LAUNCHER}\n", ""))
        self.assertIsNone(self.resolve(run, platform="linux"))
        (self.root / "utilities" / "stable_launcher" / "stable_launcher.py").unlink()
        self.assertIsNone(self.resolve(run))
        self.assertEqual(run.calls, [])


_STUB_CLIENT_SOURCE = """\
from types import SimpleNamespace


class LauncherRefused(Exception):
    pass


def select_launcher(python, script, *, run, platform):
    if platform != "darwin":
        return None
    rc, out, err = run([python, "--probe", script], 5.0)
    if rc != 0:
        raise LauncherRefused(err.strip())
    return out.strip() or None


def program_arguments(python, script, script_args, *, launcher):
    return [launcher, python, script, *script_args]


def parse_program_arguments(args):
    if not isinstance(args, list) or len(args) < 3:
        return None
    return SimpleNamespace(script=args[2], script_args=args[3:])
"""


class StubClientTests(unittest.TestCase):
    """Exercise the loaded-client branches without needing the real launcher_client."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(lf.fresh_client_import())
        self.root = self.tmp / "stub-repo"
        (self.root / ".git").mkdir(parents=True)
        folder = self.root / backup_launcher.CLIENT_FOLDER
        folder.mkdir(parents=True)
        (folder / f"{backup_launcher.CLIENT_MODULE}.py").write_text(
            _STUB_CLIENT_SOURCE, encoding="utf-8", newline="\n"
        )
        self.enterContext(lf.point_at(self.root))

    def test_load_resolve_and_program_with_stub_client(self) -> None:
        first = backup_launcher.load_launcher_client()
        second = backup_launcher.load_launcher_client()
        self.assertIsNotNone(first)
        self.assertIs(first, second)

        script = self.root / lf.ENTRY
        ok_run = LocateRoute((0, f"{lf.FIXTURE_LAUNCHER}\n", ""))
        self.assertEqual(
            backup_launcher.resolve_launcher(
                PYTHON, script, run=ok_run, platform="darwin"
            ),
            lf.FIXTURE_LAUNCHER,
        )
        self.assertEqual(ok_run.calls, [[PYTHON, "--probe", str(script)]])

        self.assertIsNone(
            backup_launcher.resolve_launcher(
                PYTHON, script, run=ok_run, platform="linux"
            )
        )

        bad_run = LocateRoute((2, "", "stub refused\n"))
        with self.assertRaisesRegex(Refused, "stub refused"):
            backup_launcher.resolve_launcher(
                PYTHON, script, run=bad_run, platform="darwin"
            )

        self.assertEqual(
            backup_launcher.launcher_program(
                lf.FIXTURE_LAUNCHER, PYTHON, str(script), ["--mode", "run"]
            ),
            [lf.FIXTURE_LAUNCHER, PYTHON, str(script), "--mode", "run"],
        )

        self.assertEqual(
            backup_agent_args._script_and_options(
                [lf.FIXTURE_LAUNCHER, PYTHON, str(script), "--mode", "run"]
            ),
            (str(script), ["--mode", "run"]),
        )
        with self.assertRaises(AgentArgsError):
            backup_agent_args._script_and_options(["bad"])

        agent_spec = backup_launchd.AgentSpec(
            home=self.tmp / "home",
            state_base=self.tmp / "state",
            python=PYTHON,
            script=script,
            schedule=os_schedule_gen.DailySchedule(hour=6, minute=0),
            git_path="/usr/bin/git",
            destination=self.tmp / "dest",
            launcher=lf.FIXTURE_LAUNCHER,
        )
        rendered = backup_launchd.render_plist(agent_spec)
        self.assertIn(lf.FIXTURE_LAUNCHER.encode("utf-8"), rendered)


if __name__ == "__main__":
    unittest.main()

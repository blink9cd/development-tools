#!/usr/bin/env python3
"""The agent's two ProgramArguments forms: rendered, read back, and the LWCR status line.

The direct form's bytes are pinned against a plist captured from render_plist before the
launcher form existed, so adding the second form provably changed nothing for the first.
launchctl never runs: the state read is handed launchd_agent's own scripted fake.
"""

from __future__ import annotations

import io
import json
import plistlib
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _fixtures as fx  # noqa: F401 - installs the src/ bootstrap
import _launcher_fixtures as lf

import backup_agent_args
import backup_launchd as bl
import launchd_agent
import os_schedule_gen
from backup_agent_args import AgentArgsError, installed_agent_from
from backup_status import AGENT_ABSENT, AGENT_LOADED

sys.path.append(str(Path(launchd_agent.__file__).resolve().parent / "tests"))

from _launchd_fixtures import ABSENT, FakeLaunchctl  # noqa: E402 - on sys.path above

#: The plist render_plist wrote for :func:`fixture_spec` before the launcher form existed.
DIRECT_PLIST = Path(__file__).resolve().parent / "plist_forms" / "direct.plist"
#: The loaded agent's print keyed on a signing identity, which needs no attention.
IDENTITY_PRINT = lf.CDHASH_PRINT.replace(
    '\t\t\t"cdhash" => {\n',
    '\t\t\t"signing-identifier" => {\n\t\t\t}\n\t\t\t"team-identifier" => {\n',
)
PRINT = ["/bin/launchctl", "print", f"gui/501/{bl.LABEL}"]


def fixture_spec(launcher: "str | None" = None) -> bl.AgentSpec:
    """The spec DIRECT_PLIST was captured from, with *launcher* set."""
    return bl.AgentSpec(
        home=Path("/opt/fixture-home"),
        state_base=Path("/opt/fixture-home/.workspace_backup"),
        python="/opt/fixture-venv/bin/python",
        script=Path(f"/opt/fixture-kit/{lf.ENTRY}"),
        schedule=os_schedule_gen.DailySchedule(hour=6, minute=0),
        git_path="/opt/fixture-git/bin/git",
        destination=Path("/opt/fixture-dest"),
        repo=Path("/opt/fixture-kit"),
        launcher=launcher,
    )


def plist_bytes(program: "list[str]") -> bytes:
    """A plist holding only *program* as its ProgramArguments."""
    return plistlib.dumps({"ProgramArguments": program})


class RenderTests(unittest.TestCase):
    def test_no_launcher_renders_todays_bytes_exactly(self) -> None:
        self.assertEqual(bl.render_plist(fixture_spec()), DIRECT_PLIST.read_bytes())

    def test_a_launcher_renders_the_launcher_form_and_changes_nothing_else(
        self,
    ) -> None:
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(lf.fresh_client_import())
        root = lf.plant_client(tmp / "kit")
        self.enterContext(lf.point_at(root))
        spec = replace(fixture_spec(lf.FIXTURE_LAUNCHER), script=root / lf.ENTRY)
        rendered = plistlib.loads(bl.render_plist(spec))
        direct = plistlib.loads(bl.render_plist(fixture_spec()))
        self.assertEqual(
            rendered.pop("ProgramArguments"),
            [
                lf.FIXTURE_LAUNCHER,
                "--python",
                spec.python,
                "--script",
                str(spec.script),
                "--",
                *bl.agent_args(spec),
            ],
        )
        self.assertEqual(rendered.pop("WorkingDirectory"), str(spec.script.parent))
        self.assertEqual(
            rendered.pop("AssociatedBundleIdentifiers"), [bl.LAUNCHER_BUNDLE_ID]
        )
        direct.pop("ProgramArguments")
        direct.pop("WorkingDirectory")
        self.assertEqual(rendered, direct)

    def test_the_direct_form_names_no_app(self) -> None:
        plist = plistlib.loads(bl.render_plist(fixture_spec()))
        self.assertNotIn("AssociatedBundleIdentifiers", plist)

    def test_the_launcher_bundle_id_is_the_launchers_layout(self) -> None:
        client = lf.real_client_file()
        if client is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        layout = json.loads(
            (client.parents[1] / "layout.json").read_text(encoding="utf-8")
        )
        self.assertEqual(bl.LAUNCHER_BUNDLE_ID, layout["bundle_id"])

    def test_a_launcher_with_no_client_at_the_tools_root_is_refused(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (tmp / ".git").mkdir()
        with lf.fresh_client_import(), lf.point_at(tmp):
            with self.assertRaises(ValueError) as caught:
                bl.render_plist(fixture_spec(lf.FIXTURE_LAUNCHER))
        self.assertIn("launcher_client is not in this tree", str(caught.exception))

    def test_a_launcher_path_is_checked_like_every_other_path(self) -> None:
        for launcher, fragment in (
            ("relative/launcher", "must be absolute"),
            ("/opt/launcher\x07", "holds a control character"),
        ):
            with self.subTest(launcher):
                err = io.StringIO()
                code = bl.install(
                    fixture_spec(launcher),
                    FakeLaunchctl(self).ctl(),
                    dry_run=True,
                    out=io.StringIO(),
                    err=err,
                )
                self.assertEqual(code, 2)
                self.assertIn(f"launcher path {fragment}", err.getvalue())

    def test_install_with_launcher_keeps_exact_python_and_script_paths(self) -> None:
        spec = fixture_spec(lf.FIXTURE_LAUNCHER)
        out = io.StringIO()
        err = io.StringIO()
        with (
            mock.patch.object(
                launchd_agent,
                "stable_path",
                side_effect=AssertionError("must not rewrite launcher paths"),
            ),
            mock.patch.object(bl, "render_plist", return_value=b"<plist/>") as render,
        ):
            code = bl.install(
                spec,
                FakeLaunchctl(self).ctl(),
                dry_run=True,
                out=out,
                err=err,
            )
        self.assertEqual(code, 0, err.getvalue())
        render.assert_called_once_with(spec)


class ReadBackTests(unittest.TestCase):
    PYTHON = "/opt/fixture-venv/bin/python"
    SCRIPT = f"/opt/fixture-kit/{lf.ENTRY}"
    ARGS = ("--mode", "run", "--repo", "/opt/fixture-kit", "--destination", "/opt/d")

    def test_the_direct_form_reads_its_script_repository_and_destination(self) -> None:
        agent = installed_agent_from(
            plist_bytes([self.PYTHON, self.SCRIPT, *self.ARGS])
        )
        self.assertEqual(
            (agent.script, agent.repo, agent.destination),
            (self.SCRIPT, "/opt/fixture-kit", "/opt/d"),
        )

    def test_the_launcher_form_reads_the_script_after_its_flags(self) -> None:
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        program = [
            lf.FIXTURE_LAUNCHER,
            "--python",
            self.PYTHON,
            "--script",
            self.SCRIPT,
            "--",
            *self.ARGS,
        ]
        agent = installed_agent_from(plist_bytes(program))
        self.assertEqual(
            (agent.script, agent.repo, agent.destination),
            (self.SCRIPT, "/opt/fixture-kit", "/opt/d"),
        )

    def test_without_the_client_the_launcher_form_is_refused_not_misread(
        self,
    ) -> None:
        program = [lf.FIXTURE_LAUNCHER, "--python", self.PYTHON, "--script", "x", "--"]
        with mock.patch.object(
            backup_agent_args, "_launcher_client", return_value=None
        ):
            with self.assertRaises(AgentArgsError) as caught:
                installed_agent_from(plist_bytes(program))
            self.assertEqual(
                str(caught.exception),
                "launcher form, but launcher_client is not in this tree",
            )
            agent = installed_agent_from(plist_bytes([self.PYTHON, self.SCRIPT]))
            self.assertEqual((agent.script, agent.repo), (self.SCRIPT, None))
            with self.assertRaises(AgentArgsError):
                installed_agent_from(plist_bytes([self.PYTHON]))

    def test_with_the_client_a_program_that_is_neither_form_is_refused(self) -> None:
        if lf.real_client_file() is None:
            self.skipTest(lf.NO_CLIENT_HERE)
        for program in ([self.PYTHON], [self.PYTHON, 3]):
            with self.subTest(program), self.assertRaises(AgentArgsError):
                installed_agent_from(plistlib.dumps({"ProgramArguments": program}))

    def test_a_binary_plist_with_a_nul_in_program_arguments_is_refused(self) -> None:
        for program in (
            [self.PYTHON, "/opt/bad\x00script.py"],
            [self.PYTHON, self.SCRIPT, "--destination", "/opt/bad\x00dest"],
        ):
            data = plistlib.dumps(
                {"ProgramArguments": program}, fmt=plistlib.FMT_BINARY
            )
            with self.subTest(program), self.assertRaises(AgentArgsError) as caught:
                installed_agent_from(data)
            self.assertIn("NUL", str(caught.exception))


class LwcrTests(unittest.TestCase):
    def reading(self, answer: "tuple[int, str, str]") -> bl.AgentReading:
        fake = FakeLaunchctl(self)
        fake.expect(PRINT, answer)
        return bl.agent_reading(fake.ctl())

    def test_a_cdhash_lwcr_adds_the_reason_line(self) -> None:
        self.assertEqual(
            self.reading((0, lf.CDHASH_PRINT, "")),
            bl.AgentReading(AGENT_LOADED, (launchd_agent.LWCR_CDHASH_REASON,)),
        )

    def test_an_identity_lwcr_or_an_absent_agent_adds_none(self) -> None:
        self.assertEqual(
            self.reading((0, IDENTITY_PRINT, "")), bl.AgentReading(AGENT_LOADED)
        )
        self.assertEqual(self.reading(ABSENT), bl.AgentReading(AGENT_ABSENT))


if __name__ == "__main__":
    unittest.main()

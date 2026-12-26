"""Tests for the stable spelling of a path inside a Homebrew keg, against real folders."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import launchd_agent


class StablePathTest(unittest.TestCase):
    """stable_path over a temporary Homebrew prefix with two versions of one formula."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prefix = Path(tmp.name).resolve() / "homebrew"
        self.old = self.make_keg("1.0.0")
        self.new = self.make_keg("1.1.0")
        self.opt = self.prefix / "opt" / "tool"
        self.opt.parent.mkdir()
        self.link(self.old)

    def make_keg(self, version: str) -> Path:
        """One installed version, holding the script an agent runs."""
        keg = self.prefix / "Cellar" / "tool" / version
        (keg / "libexec").mkdir(parents=True)
        (keg / "libexec" / "tool.py").write_text(
            version, encoding="utf-8", newline="\n"
        )
        return keg

    def link(self, keg: Path) -> None:
        """Point the formula's opt link at `keg`, as install and upgrade do."""
        self.opt.unlink(missing_ok=True)
        self.opt.symlink_to(keg, target_is_directory=True)

    def test_a_keg_path_is_named_through_the_formulas_opt_link(self) -> None:
        self.assertEqual(
            launchd_agent.stable_path(self.old / "libexec" / "tool.py"),
            self.opt / "libexec" / "tool.py",
        )

    def test_the_stable_path_reaches_the_new_version_after_an_upgrade(self) -> None:
        stable = launchd_agent.stable_path(self.old / "libexec" / "tool.py")
        self.link(self.new)
        self.assertEqual(stable.read_text(encoding="utf-8"), "1.1.0")

    def test_a_link_inside_the_keg_is_not_followed(self) -> None:
        # A virtual environment's python is a link to the base interpreter; following it
        # would name an interpreter without the environment's packages.
        python = self.old / "libexec" / "python"
        python.symlink_to(self.prefix / "elsewhere")
        self.assertEqual(
            launchd_agent.stable_path(python), self.opt / "libexec" / "python"
        )

    def test_a_version_the_link_does_not_name_keeps_its_own_path(self) -> None:
        # Named through opt, an install run from the old version would start the new one.
        self.link(self.new)
        script = self.old / "libexec" / "tool.py"
        self.assertEqual(launchd_agent.stable_path(script), script)

    def test_a_keg_with_no_opt_link_keeps_its_own_path(self) -> None:
        self.opt.unlink()
        script = self.old / "libexec" / "tool.py"
        self.assertEqual(launchd_agent.stable_path(script), script)

    def test_a_path_outside_a_keg_is_unchanged(self) -> None:
        for path in (
            self.prefix / "checkout" / "tool.py",
            self.opt / "libexec" / "tool.py",
            self.prefix / "Cellar",
            self.prefix / "Cellar" / "tool",
            Path("tool.py"),
        ):
            with self.subTest(path=path):
                self.assertEqual(launchd_agent.stable_path(path), path)

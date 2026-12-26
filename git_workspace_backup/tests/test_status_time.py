#!/usr/bin/env python3
"""``--mode status`` ends by itself, inside the time Watchpost gives it, whatever hangs.

A fake clock moves by the limit each hung call was given, so the sum a real hang would take
is measured without waiting for it. A failed run already on file is named every time, since a
command killed from outside prints nothing at all. The last cases cover a git too slow to say
which checkout this is: its own files say so instead, and an answer that needs git is late,
never "could not run".
"""

from __future__ import annotations

import threading
import time
import unittest
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from unittest import mock

import _cli_case as cc
import _fixtures as fx

import backup_fs
import backup_launchd
import backup_proc
import backup_roots
import backup_status
import backup_status_time as bt
import git_workspace_backup as wb
from backup_ledger import read_last_run, write_last_run
from backup_model import OUTCOME_FAILED, RunRecord

#: What Watchpost gives one check (``CHECK_TIMEOUT`` in its ``wp_collect.py``).
WATCHPOST_LIMIT_S = 90.0
#: What status promises itself, which leaves the rest for starting up and for a kill.
BUDGET_S = 70.0
MANIFEST = "manifest"
#: Every read status waits for, by a word of its command; the manifest is a file.
READS = ("git ", "launchctl", MANIFEST, "osascript")
#: Git's last question about the checkout, asked where the first answer pointed.
GIT_CONFIRMS = "--show-toplevel"
FAILURE = "fixture failure on file"
LATE = (backup_proc.TIMEOUT_RC, "", "timed out")


class TimedCase(cc.CliCase):
    """A complete snapshot on file, and a clock that only a hung call moves."""

    def setUp(self) -> None:
        super().setUp()
        self.write_plist()
        self.assertEqual(self.main("--mode", "run"), 0)
        good_run = read_last_run(self.state())
        assert good_run is not None
        self.good_run = good_run
        self.at = 0.0
        #: The words of the reads that hang, and what each takes past its limit.
        self.hung: tuple[str, ...] = ()
        self.overrun = 0.0
        #: What every command that answers takes to do it, when that is within its limit.
        self.takes = 0.0
        #: Each hung read's limit, in order.
        self.waits: list[tuple[str, float]] = []
        self.enterContext(
            mock.patch.object(bt, "read_manifest_or_late", self.read_manifest)
        )

    def fail_the_last_run(self) -> None:
        """Put a failed last run on file."""
        record = RunRecord(
            "2026-09-14T06:00:00", OUTCOME_FAILED, FAILURE, cc.FIRST_NAME, ()
        )
        write_last_run(self.state(), record)

    def restore_the_good_run(self) -> None:
        """Put the last run back to a good one."""
        write_last_run(self.state(), self.good_run)

    def waited(self, line: str, limit: float) -> bool:
        """Whether *line* is a hung read, having moved the clock by its *limit*."""
        for word in self.hung:
            if word in line:
                self.waits.append((word, limit))
                self.at += limit + self.overrun
                return True
        return False

    def read_manifest(self, path: Path, timeout: float) -> "bytes | None":
        """The manifest's bytes, or a wait of the whole limit when it hangs."""
        if self.waited(MANIFEST, timeout):
            raise backup_fs.ReadTimedOut
        return path.read_bytes()

    def timed_run(
        self, argv: Sequence[str], cwd: "Path | None", timeout: float
    ) -> "tuple[int, str, str]":
        """The fixture runner's answer, or a wait of the whole limit for a hung command."""
        line = " ".join([Path(argv[0]).name, *argv[1:]])
        if self.waited(line, timeout):
            return LATE
        self.at += min(self.takes, timeout)
        return LATE if self.takes > timeout else self.fixture(argv, cwd, timeout)

    def timed_host(self, start: "Path | None" = None) -> wb.Host:
        """The fixture host on this case's clock, started in *start* when given."""
        self.fixture = self.fake_runner()
        waiter = backup_launchd.Waiter(clock=lambda: self.at, sleep=lambda _s: None)
        host = replace(self.host(self.fixture), run=self.timed_run, waiter=waiter)
        return host if start is None else replace(host, start=start)

    def status(self, *hung: str, start: "Path | None" = None) -> "tuple[int, float]":
        """``--mode status`` with *hung* hanging: its code and the seconds it took."""
        self.hung, self.waits, self.at = hung, [], 0.0
        code = self.main("--mode", "status", host=self.timed_host(start))
        return code, self.at


class BudgetTests(TimedCase):
    def assert_failure_named(self, code: int) -> None:
        """The failed run on file decided the code, and is named."""
        self.assertEqual(code, 1, self.err.getvalue())
        self.assertIn(FAILURE, self.err.getvalue())

    def test_a_quick_healthy_status_is_healthy(self) -> None:
        self.assertEqual(self.status(), (0, 0.0), self.err.getvalue())

    def test_each_single_hung_read_hides_nothing_and_ends_in_time(self) -> None:
        self.fail_the_last_run()
        for word in (*READS, GIT_CONFIRMS):
            with self.subTest(word):
                code, took = self.status(word)
                self.assertEqual([hung for hung, _ in self.waits], [word])
                self.assert_failure_named(code)
                self.assertLessEqual(took, BUDGET_S)
                self.assertNotIn("the time ran out first", self.err.getvalue())

    def test_a_hung_manifest_and_upload_query_end_in_time(self) -> None:
        self.fail_the_last_run()
        code, took = self.status(MANIFEST, "osascript")
        self.assert_failure_named(code)
        self.assertEqual(len(self.waits), 2)
        self.assertLessEqual(took, BUDGET_S)

    def test_every_read_hanging_at_once_is_still_tried_and_ends_in_time(self) -> None:
        self.fail_the_last_run()
        code, took = self.status(*READS)
        self.assert_failure_named(code)
        self.assertEqual([hung for hung, _ in self.waits], list(READS))
        self.assertTrue(all(limit >= 10.0 for _, limit in self.waits), self.waits)
        self.assertLessEqual(took, BUDGET_S)

    def test_a_kill_that_drags_on_still_ends_inside_watchposts_limit(self) -> None:
        self.fail_the_last_run()
        self.overrun = 5.0
        code, took = self.status(*READS)
        self.assert_failure_named(code)
        self.assertLess(took, WATCHPOST_LIMIT_S)

    def test_reads_the_time_never_reached_say_they_were_not_checked(self) -> None:
        self.overrun = BUDGET_S
        code, _ = self.status("launchctl")
        self.assertEqual(code, 75)
        said = self.err.getvalue()
        self.assertIn("the launchd agent's state was not read in time", said)
        for what in ("the newest snapshot's manifest", "the newest snapshot's upload"):
            self.assertIn(what, said)
        self.assertEqual(said.count("was not checked: the time ran out first"), 2)
        self.assertEqual([hung for hung, _ in self.waits], ["launchctl"])

    def test_a_mac_that_is_evenly_slow_is_still_healthy(self) -> None:
        # Git asks three questions and has nothing left over from an earlier read.
        self.takes = 8.0
        code, took = self.status()
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertLessEqual(took, BUDGET_S)

    def test_a_destination_that_never_lists_hides_nothing(self) -> None:
        self.fail_the_last_run()
        release = threading.Event()
        self.addCleanup(release.set)

        def stuck(*_args: object) -> "tuple[tuple[str, ...], int]":
            release.wait(30)
            return (), 0

        with (
            mock.patch.object(backup_status, "untracked_snapshots", stuck),
            mock.patch.object(backup_status, "LISTING_LIMIT_S", 0.05),
        ):
            began = time.monotonic()
            code, _ = self.status()
            self.assertLess(time.monotonic() - began, 20)
            self.assert_failure_named(code)
            # It costs a note, never the code: nothing the verdict needs was in it.
            self.restore_the_good_run()
            code, _ = self.status()
        self.assertEqual(code, 0, self.err.getvalue())
        self.assertIn("was not listed in time", self.out.getvalue())

    def test_time_nobody_used_goes_to_the_reads_after(self) -> None:
        self.status("osascript")
        self.assertEqual(self.waits, [("osascript", backup_proc.OSASCRIPT_TIMEOUT_S)])

    def test_a_run_keeps_gits_own_long_bound(self) -> None:
        limits: list[float] = []
        host = self.timed_host()

        def run(
            argv: Sequence[str], cwd: "Path | None", timeout: float
        ) -> "tuple[int, str, str]":
            if argv[0] == "git":
                limits.append(timeout)
            return self.fixture(argv, cwd, timeout)

        self.main("--mode", "run", "--dry-run", host=replace(host, run=run))
        self.assertEqual(set(limits), {backup_proc.GIT_TIMEOUT_S})


class LateGitTests(TimedCase):
    """Git never says which checkout this is."""

    def test_a_late_git_alone_exits_75(self) -> None:
        for start in (self.tree.workspace, self.tree.tmp / "wt"):
            with self.subTest(start=start.name):
                code, _ = self.status("git ", start=start)
                self.assertEqual(code, 75, self.err.getvalue())
                self.assertIn(
                    "git's answer about the checkout was not read in time",
                    self.err.getvalue(),
                )

    def test_a_checkout_only_git_could_find_is_late_not_unrunnable(self) -> None:
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        code, _ = self.status("git ", start=outside)
        self.assertEqual(code, 75)
        self.assert_one_error_line("git was too slow to say which checkout")

    def test_a_broken_configuration_beside_it_keeps_its_code(self) -> None:
        pyproject = self.tree.workspace / "pyproject.toml"
        pyproject.write_text("not = = toml", encoding="utf-8", newline="\n")
        code, _ = self.status("git ")
        self.assertEqual(code, 2)
        self.assertNotIn("too slow", self.err.getvalue())

    def test_a_git_that_answered_no_still_cannot_run(self) -> None:
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        self.assertEqual(self.status(start=outside)[0], 2)

    def test_a_run_never_takes_the_files_word_for_git(self) -> None:
        self.hung = ("git ",)
        code = self.main("--mode", "run", "--dry-run", host=self.timed_host())
        self.assertEqual(code, 2)


class CheckoutOnDiskTests(cc.CliCase):
    """The primary checkout, as its own files name it."""

    def found(self, start: Path) -> "Path | None":
        """The workspace found from *start*, if any."""
        roots = backup_roots.roots_on_disk(start, self.tree.home)
        return None if roots is None else roots.workspace

    def test_a_folder_inside_a_checkout_finds_its_top(self) -> None:
        for start in (self.tree.workspace / ".notes", self.tree.tmp / "wt"):
            with self.subTest(start.name):
                self.assertEqual(self.found(start), self.tree.workspace)

    def test_a_git_file_naming_no_shared_folder_finds_nothing(self) -> None:
        folder = self.tmp / "module"
        folder.mkdir()
        entry = folder / ".git"
        separate = self.tmp / "separate"
        separate.mkdir()
        (separate / "commondir").write_text(".\n", encoding="utf-8", newline="\n")
        for text in ("gitdir: ../nowhere\n", f"gitdir: {separate}\n", "junk\n"):
            with self.subTest(text):
                entry.write_text(text, encoding="utf-8", newline="\n")
                self.assertIsNone(self.found(folder))
        entry.write_bytes(b"\xff\xfe")
        self.assertIsNone(self.found(folder))

    def test_an_empty_git_folder_is_passed_over(self) -> None:
        inner = self.tree.workspace / "cache" / "inner"
        (inner / ".git").mkdir(parents=True)
        self.assertEqual(self.found(inner), self.tree.workspace)

    def test_the_answer_is_gits_own(self) -> None:
        told = fx.git(
            self.tree.tmp / "wt",
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        )
        self.assertEqual(self.found(self.tree.tmp / "wt"), Path(told.strip()).parent)


if __name__ == "__main__":
    unittest.main()

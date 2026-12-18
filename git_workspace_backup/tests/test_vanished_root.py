#!/usr/bin/env python3
"""Vanished is judged under the very root the run walked, and only real absence qualifies.

A member or folder is vanished only when its root is still the directory the walk started
in (same device and inode) and the path beneath it is provably gone, judged the way the read
opens it: relative to the root, following no link below it, and within a time bound. A root
removed or replaced after the walk, a symlink in the way, or a check that hangs is a failure.
An entry whose every match vanished is itself a failure, as is one whose matches all vanished
before the walk reached them.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import _fixtures as fx  # noqa: F401 - installs the src/ bootstrap

import backup_run as brun
import backup_vanish as bvn
import backup_zip as bz
from backup_model import Ledger
from backup_promote import PruneResult

#: Long enough for a real check, short enough that a hung one fails the test quickly.
_SHORT_BOUND_S = 0.2


class _RootCase(unittest.TestCase):
    """A home root holding a sweep's work folder of two files, beside one kept file."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.tmp / "home"
        self.work = self.home / "sweep" / "work"
        self.work.mkdir(parents=True)
        for name in ("a.ndjson", "b.ndjson"):
            (self.work / name).write_text(name, encoding="utf-8", newline="\n")
        self.out = self.tmp / "out" / "extras.zip"

    def write(self, *patterns: str) -> bz.ZipResult:
        """Archive *patterns* (the work folder by default) from the home root."""
        chosen = patterns or ("sweep/work",)
        return bz.write_zip(self.out, (bz.ZipSource("home", self.home, chosen),))

    def write_then(self, change: Callable[[], object], *patterns: str) -> bz.ZipResult:
        """Archive *patterns*, calling *change* between the walk and the reads."""
        walk = bz.expand

        def walk_then_change(root: Path, pattern: str) -> bz.Expansion:
            found = walk(root, pattern)
            change()
            return found

        with mock.patch.object(bz, "expand", side_effect=walk_then_change):
            return self.write(*patterns)


class RootChangedTests(_RootCase):
    def test_a_root_removed_after_the_walk_fails_every_member(self) -> None:
        result = self.write_then(lambda: shutil.rmtree(self.home))
        self.assertEqual(result.vanished, ())
        self.assertEqual(
            [(f.item, f.reason) for f in result.failed],
            [
                ("home/sweep/work/a.ndjson", bvn.ROOT_CHANGED_REASON),
                ("home/sweep/work/b.ndjson", bvn.ROOT_CHANGED_REASON),
            ],
        )

    def test_a_root_replaced_by_another_directory_fails_every_member(self) -> None:
        def replace_root() -> None:
            self.home.rename(self.tmp / "old-home")
            (self.home / "sweep").mkdir(parents=True)

        result = self.write_then(replace_root)
        self.assertEqual(result.vanished, ())
        self.assertEqual({f.reason for f in result.failed}, {bvn.ROOT_CHANGED_REASON})
        self.assertEqual(len(result.failed), 2)

    def test_a_root_replaced_by_a_file_fails_every_member(self) -> None:
        def replace_root() -> None:
            shutil.rmtree(self.home)
            self.home.write_text("not a folder", encoding="utf-8", newline="\n")

        result = self.write_then(replace_root)
        self.assertEqual(result.vanished, ())
        self.assertEqual({f.reason for f in result.failed}, {bvn.ROOT_CHANGED_REASON})

    def test_a_root_replaced_during_the_walk_fails_the_folder_it_was_listing(
        self,
    ) -> None:
        scan = os.scandir

        def replace_root_then_scan(path: "int | str | Path") -> object:
            if not isinstance(path, int) and Path(path) == self.work:
                self.home.rename(self.tmp / "old-home")
                self.home.mkdir()
            return scan(path)

        with mock.patch.object(bz.os, "scandir", side_effect=replace_root_then_scan):
            result = self.write()
        self.assertEqual(result.vanished, ())
        self.assertIn(
            ("home/sweep/work", f"unreadable directory: {bvn.ROOT_CHANGED_REASON}"),
            [(f.item, f.reason) for f in result.failed],
        )

    def test_a_root_missing_when_the_walk_starts_has_no_identity(self) -> None:
        self.assertIsNone(bvn.root_identity(self.tmp / "never-there"))
        self.assertEqual(
            bvn.judge_absence(self.home, "x", None), bvn.Absence.ROOT_CHANGED
        )

    def test_a_root_that_is_a_file_has_no_identity(self) -> None:
        plain = self.tmp / "plain"
        plain.write_text("p", encoding="utf-8", newline="\n")
        self.assertIsNone(bvn.root_identity(plain))

    def test_a_symlinked_root_judges_the_folder_it_names(self) -> None:
        link = self.tmp / "home-link"
        link.symlink_to(self.home, target_is_directory=True)
        identity = bvn.root_identity(link)
        (self.work / "a.ndjson").unlink()
        self.assertEqual(
            bvn.judge_absence(link, "sweep/work/a.ndjson", identity),
            bvn.Absence.VANISHED,
        )


class EveryMatchVanishedTests(_RootCase):
    def test_an_entry_whose_every_match_vanished_at_read_time_fails(self) -> None:
        result = self.write_then(lambda: shutil.rmtree(self.work))
        self.assertEqual(
            result.vanished, ("home/sweep/work/a.ndjson", "home/sweep/work/b.ndjson")
        )
        self.assertEqual(
            [(f.item, f.reason) for f in result.failed],
            [("home:sweep/work", bz.EVERY_MATCH_VANISHED)],
        )

    def test_an_entry_with_one_match_left_does_not_fail(self) -> None:
        result = self.write_then(lambda: (self.work / "a.ndjson").unlink())
        self.assertEqual(result.failed, ())
        self.assertEqual(result.vanished, ("home/sweep/work/a.ndjson",))

    def test_an_entry_whose_only_matches_vanished_at_walk_time_matched_nothing(
        self,
    ) -> None:
        scan = os.scandir

        def delete_work_then_scan(path: "int | str | Path") -> object:
            if not isinstance(path, int) and Path(path) == self.work:
                shutil.rmtree(self.work)
            return scan(path)

        with mock.patch.object(bz.os, "scandir", side_effect=delete_work_then_scan):
            result = self.write()
        self.assertEqual(result.vanished, ("home/sweep/work",))
        self.assertEqual(
            [(f.item, f.reason) for f in result.failed],
            [("home:sweep/work", "matched no files")],
        )


class FollowsTheReadPathTests(_RootCase):
    def test_a_parent_replaced_by_a_file_is_vanished_under_an_unchanged_root(
        self,
    ) -> None:
        def parent_becomes_a_file() -> None:
            if not self.work.is_dir():
                return  # the second entry's walk already saw the file
            shutil.rmtree(self.work)
            self.work.write_text("now a file", encoding="utf-8", newline="\n")

        result = self.write_then(parent_becomes_a_file, "sweep/work", "sweep")
        self.assertEqual(
            result.vanished, ("home/sweep/work/a.ndjson", "home/sweep/work/b.ndjson")
        )
        # The first entry lost every match; the second still archived the new file.
        self.assertEqual([f.item for f in result.failed], ["home:sweep/work"])

    def test_a_middle_folder_swapped_for_a_link_is_not_vanished(self) -> None:
        # The link names a folder without the file, so following it would read "gone".
        empty = self.tmp / "empty"
        empty.mkdir()

        def swap_for_link() -> None:
            shutil.rmtree(self.work)
            self.work.symlink_to(empty, target_is_directory=True)

        result = self.write_then(swap_for_link)
        self.assertEqual(result.vanished, ())
        self.assertEqual({f.reason for f in result.failed}, {bz.UNREADABLE_MEMBER})

    def test_a_middle_folder_swapped_for_a_link_loop_is_not_vanished(self) -> None:
        identity = bvn.root_identity(self.home)
        shutil.rmtree(self.work)
        self.work.symlink_to(self.work)
        self.assertEqual(
            bvn.judge_absence(self.home, "sweep/work/a.ndjson", identity),
            bvn.Absence.PRESENT,
        )

    def test_a_folder_on_the_way_that_cannot_be_searched_is_not_vanished(
        self,
    ) -> None:
        identity = bvn.root_identity(self.home)
        (self.home / "sweep").chmod(0)
        self.addCleanup((self.home / "sweep").chmod, 0o700)
        self.assertEqual(
            bvn.judge_absence(self.home, "sweep/work/a.ndjson", identity),
            bvn.Absence.PRESENT,
        )

    def test_a_folder_that_cannot_be_opened_is_not_vanished(self) -> None:
        # Searchable but not readable: stat passes, the open beneath it is refused.
        identity = bvn.root_identity(self.home)
        self.work.chmod(0o300)
        self.addCleanup(self.work.chmod, 0o700)
        self.assertEqual(
            bvn.judge_absence(self.home, "sweep/work/gone", identity),
            bvn.Absence.PRESENT,
        )

    def test_a_folder_gone_between_its_stat_and_its_open_is_vanished(self) -> None:
        identity = bvn.root_identity(self.home)
        opened = os.open

        def remove_then_open(path: str, flags: int, *args: object, **kw: int) -> int:
            if path == "work":
                shutil.rmtree(self.work)
            return opened(path, flags, *args, **kw)  # type: ignore[arg-type]

        with mock.patch.object(bvn.os, "open", side_effect=remove_then_open):
            verdict = bvn.judge_absence(self.home, "sweep/work/a.ndjson", identity)
        self.assertEqual(verdict, bvn.Absence.VANISHED)

    def test_a_present_file_is_present(self) -> None:
        identity = bvn.root_identity(self.home)
        self.assertEqual(
            bvn.judge_absence(self.home, "sweep/work/a.ndjson", identity),
            bvn.Absence.PRESENT,
        )

    def test_a_last_component_whose_stat_fails_otherwise_is_present(self) -> None:
        identity = bvn.root_identity(self.home)
        with mock.patch.object(bvn.os, "stat", side_effect=PermissionError("refused")):
            verdict = bvn.judge_absence(self.home, "a.ndjson", identity)
        self.assertEqual(verdict, bvn.Absence.PRESENT)

    def test_an_unsafe_name_is_present(self) -> None:
        identity = bvn.root_identity(self.home)
        self.assertEqual(
            bvn.judge_absence(self.home, "../outside", identity), bvn.Absence.PRESENT
        )


class BoundedCheckTests(_RootCase):
    def test_a_check_that_hangs_is_present_so_the_member_fails(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def hang(*_: object) -> bvn.Absence:
            release.wait(timeout=30.0)
            return bvn.Absence.VANISHED

        with (
            mock.patch.object(bvn, "_judge_unbounded", side_effect=hang),
            mock.patch.object(bvn, "ABSENCE_CHECK_TIMEOUT_S", _SHORT_BOUND_S),
        ):
            result = self.write_then(lambda: (self.work / "a.ndjson").unlink())
        self.assertEqual(result.vanished, ())
        self.assertEqual(
            [(f.item, f.reason) for f in result.failed],
            [("home/sweep/work/a.ndjson", bz.UNREADABLE_MEMBER)],
        )

    def test_a_check_that_raises_is_present(self) -> None:
        with mock.patch.object(bvn, "_judge_unbounded", side_effect=OSError("stuck")):
            verdict = bvn.judge_absence(self.home, "x", bvn.root_identity(self.home))
        self.assertEqual(verdict, bvn.Absence.PRESENT)


class VanishedLineCapTests(unittest.TestCase):
    def test_the_run_line_names_the_first_few_vanished_items_then_counts_the_rest(
        self,
    ) -> None:
        names = [f"home/w/{index}" for index in range(8)]
        line = brun.summarize_run("snap", (), PruneResult(Ledger(), (), ()), names)
        self.assertIn(
            "8 vanished item(s): home/w/0, home/w/1, home/w/2, home/w/3, home/w/4 "
            "and 3 more",
            line,
        )
        self.assertNotIn("home/w/5", line)


if __name__ == "__main__":
    unittest.main()

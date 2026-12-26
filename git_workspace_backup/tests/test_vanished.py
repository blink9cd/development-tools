#!/usr/bin/env python3
"""A source that vanishes while a run reads it is recorded as vanished, never as a failure.

A tool that cleans up its own temporary files can remove one between the walk listing it and
the archive reading it, or remove the whole folder it sat in. Such an item is counted and
listed apart from the failed items and leaves the run complete. A source still present that
cannot be read, or whose read outlives its bound, stays a failure.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from _run_case import FIRST_NAME, RunCase
from _status_case import COMPLETE_RUN, HEALTHY, MANIFEST, text_of

import backup_run as brun
import backup_status as bs
import backup_zip as bz
from backup_ledger import parse_run_record, run_record_to_json
from backup_manifest import MANIFEST_NAME, manifest_to_json, parse_manifest
from backup_model import OUTCOME_COMPLETE, OUTCOME_INCOMPLETE, FailedItem, RunRecord
from backup_vanish import root_identity

#: The key both records carry their vanished items under, written only when there are any.
_VANISHED_KEY = '"vanished"'


class _ZipCase(unittest.TestCase):
    """A home root holding a sweep's work folder, and the archive written from it."""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.tmp / "home"
        self.work = self.home / "sweep" / "work"
        self.work.mkdir(parents=True)
        for name in ("a.ndjson", "b.ndjson"):
            (self.work / name).write_text(name, encoding="utf-8", newline="\n")
        (self.home / "sweep" / "keep.txt").write_text(
            "k", encoding="utf-8", newline="\n"
        )
        self.out = self.tmp / "out" / "extras.zip"

    def write(self) -> bz.ZipResult:
        """Archive the whole sweep folder from the home root."""
        return bz.write_zip(self.out, (bz.ZipSource("home", self.home, ("sweep",)),))

    def lock(self, directory: Path) -> None:
        """Make *directory* unreadable for this test, restoring it before cleanup."""
        directory.chmod(0)
        self.addCleanup(directory.chmod, 0o700)


class VanishedMemberTests(_ZipCase):
    def test_a_file_deleted_before_its_read_is_vanished_not_failed(self) -> None:
        read = bz.read_member

        def delete_then_read(
            root: Path, rel: str, timeout: float, *, spool_dir: "Path | None" = None
        ) -> "bz.StreamedMember | None":
            if rel.endswith("a.ndjson"):
                (root / rel).unlink()
            return read(root, rel, timeout, spool_dir=spool_dir)

        with mock.patch.object(bz, "read_member", side_effect=delete_then_read):
            result = self.write()
        self.assertEqual(result.failed, ())
        self.assertEqual(result.vanished, ("home/sweep/work/a.ndjson",))
        self.assertEqual(
            [member.name for member in result.members],
            ["home/sweep/keep.txt", "home/sweep/work/b.ndjson"],
        )

    def test_a_folder_deleted_after_the_walk_makes_each_file_in_it_vanished(
        self,
    ) -> None:
        walk = bz.expand

        def walk_then_delete(root: Path, pattern: str) -> bz.Expansion:
            found = walk(root, pattern)
            shutil.rmtree(self.work)
            return found

        with mock.patch.object(bz, "expand", side_effect=walk_then_delete):
            result = self.write()
        self.assertEqual(result.failed, ())
        self.assertEqual(
            result.vanished,
            ("home/sweep/work/a.ndjson", "home/sweep/work/b.ndjson"),
        )

    def test_a_folder_deleted_during_the_walk_is_vanished_not_unreadable(
        self,
    ) -> None:
        scan = os.scandir

        def delete_work_then_scan(path: "int | str | Path") -> object:
            # rmtree lists by descriptor through this same function; only the walk's
            # listing of the work folder is raced.
            if not isinstance(path, int) and Path(path) == self.work:
                shutil.rmtree(self.work)
            return scan(path)

        with mock.patch.object(bz.os, "scandir", side_effect=delete_work_then_scan):
            result = self.write()
        self.assertEqual(result.failed, ())
        self.assertEqual(result.vanished, ("home/sweep/work",))
        self.assertEqual(
            [member.name for member in result.members], ["home/sweep/keep.txt"]
        )

    def test_a_file_gone_before_its_open_is_vanished_once_for_two_patterns(
        self,
    ) -> None:
        # The walk listed it; the open then meets FileNotFoundError. Both patterns reach
        # it, and it is recorded once; each entry, having lost its only match, fails.
        found = bz.Expansion(
            files=("gone.ndjson",),
            symlinks=(),
            unreadable_dirs=(),
            root=root_identity(self.home),
        )
        source = bz.ZipSource("home", self.home, ("a", "b"))
        with mock.patch.object(bz, "expand", return_value=found):
            result = bz.write_zip(self.out, (source,))
        self.assertEqual(result.vanished, ("home/gone.ndjson",))
        self.assertEqual(
            [(f.item, f.reason) for f in result.failed],
            [("home:a", bz.EVERY_MATCH_VANISHED), ("home:b", bz.EVERY_MATCH_VANISHED)],
        )

    def test_a_missing_root_is_still_a_failure(self) -> None:
        missing = self.tmp / "never-there"
        result = bz.write_zip(self.out, (bz.ZipSource("home", missing, ("x",)),))
        self.assertEqual(result.vanished, ())
        self.assertEqual(
            [failure.item for failure in result.failed], ["home", "home:x"]
        )


class PresentFailureTests(_ZipCase):
    def test_a_present_unreadable_file_is_a_failure(self) -> None:
        self.lock(self.work / "a.ndjson")
        result = self.write()
        self.assertEqual(result.vanished, ())
        self.assertEqual(
            [(f.item, f.reason) for f in result.failed],
            [("home/sweep/work/a.ndjson", bz.UNREADABLE_MEMBER)],
        )

    def test_a_file_whose_folder_became_unreadable_is_a_failure(self) -> None:
        walk = bz.expand

        def walk_then_lock(root: Path, pattern: str) -> bz.Expansion:
            found = walk(root, pattern)
            self.lock(self.work)
            return found

        with mock.patch.object(bz, "expand", side_effect=walk_then_lock):
            result = self.write()
        self.assertEqual(result.vanished, ())
        self.assertEqual(
            [f.item for f in result.failed],
            ["home/sweep/work/a.ndjson", "home/sweep/work/b.ndjson"],
        )

    def test_a_timeout_on_a_present_file_is_a_failure(self) -> None:
        # The bounded reader raises ReadTimedOut for a read that outlived its bound.
        with mock.patch.object(bz, "call_or_late", side_effect=bz.ReadTimedOut):
            result = self.write()
        self.assertEqual(result.vanished, ())
        self.assertEqual(len(result.failed), 3)
        self.assertEqual({f.reason for f in result.failed}, {bz.UNREADABLE_MEMBER})


class VanishedRunTests(RunCase):
    def run_deleting(self, doomed: str) -> int:
        """Run once, deleting the source *doomed* (root-relative) just before its read."""
        read = bz.read_member

        def delete_then_read(
            root: Path, rel: str, timeout: float, *, spool_dir: "Path | None" = None
        ) -> "bz.StreamedMember | None":
            if rel == doomed:
                (root / rel).unlink()
            return read(root, rel, timeout, spool_dir=spool_dir)

        with mock.patch.object(bz, "read_member", side_effect=delete_then_read):
            return self.run_backup(self.request())

    def test_a_run_whose_only_problem_is_a_vanished_file_is_complete(self) -> None:
        # The extras entry keeps its other file, so it still covers something.
        notes = self.tree.workspace / ".notes"
        (notes / "tmp.md").write_text("t", encoding="utf-8", newline="\n")
        code = self.run_deleting(".notes/tmp.md")
        self.assertEqual(code, brun.EXIT_OK, self.err.getvalue())
        manifest = parse_manifest(
            (self.destination / FIRST_NAME / MANIFEST_NAME).read_bytes()
        )
        assert manifest is not None
        self.assertTrue(manifest.complete)
        gone = ("workspace/.notes/tmp.md",)
        self.assertEqual((manifest.failed, manifest.vanished), ((), gone))
        record = self.last_run()
        self.assertEqual(record.outcome, OUTCOME_COMPLETE)
        self.assertEqual((record.failed, record.vanished), ((), gone))
        self.assertIn("1 vanished item(s): workspace/.notes/tmp.md", record.detail)
        self.assertIn("1 vanished item(s)", self.out.getvalue())
        self.assertEqual(self.notes, [])

    def test_a_run_whose_entry_lost_its_only_file_is_incomplete(self) -> None:
        code = self.run_deleting(".zshrc")
        self.assertEqual(code, brun.EXIT_ATTENTION, self.err.getvalue())
        record = self.last_run()
        self.assertEqual(record.outcome, OUTCOME_INCOMPLETE)
        self.assertEqual(record.vanished, ("home/.zshrc",))
        self.assertIn(FailedItem("home:.zshrc", bz.EVERY_MATCH_VANISHED), record.failed)


class VanishedStatusTests(unittest.TestCase):
    def test_status_is_healthy_and_counts_the_vanished_items(self) -> None:
        last = replace(COMPLETE_RUN, vanished=("home/a", "home/b"))
        verdict = bs.judge(replace(HEALTHY, last_run=last))
        self.assertEqual(verdict.code, bs.EXIT_HEALTHY)
        self.assertIn(
            "2 items vanished during the last run (not failures)", text_of(verdict)
        )
        one = bs.judge(replace(HEALTHY, last_run=replace(last, vanished=("home/a",))))
        self.assertIn(
            "1 item vanished during the last run (not a failure)", text_of(one)
        )

    def test_status_says_nothing_of_vanishing_when_none_did(self) -> None:
        self.assertNotIn("vanished", text_of(bs.judge(HEALTHY)))


class VanishedRecordTests(unittest.TestCase):
    def test_a_run_record_round_trips_its_vanished_items(self) -> None:
        record = RunRecord("t", OUTCOME_COMPLETE, "d", "s", (), ("home/a", "home/b"))
        self.assertEqual(parse_run_record(run_record_to_json(record).encode()), record)

    def test_a_run_record_with_none_omits_the_key_and_round_trips(self) -> None:
        text = run_record_to_json(COMPLETE_RUN)
        self.assertNotIn(_VANISHED_KEY, text)
        self.assertEqual(parse_run_record(text.encode()), COMPLETE_RUN)

    def test_a_manifest_round_trips_its_vanished_items(self) -> None:
        manifest = replace(MANIFEST, vanished=("home/sweep/work",))
        self.assertEqual(parse_manifest(manifest_to_json(manifest).encode()), manifest)

    def test_a_manifest_with_none_omits_the_key_and_round_trips(self) -> None:
        text = manifest_to_json(MANIFEST)
        self.assertNotIn(_VANISHED_KEY, text)
        self.assertEqual(parse_manifest(text.encode()), MANIFEST)

    def test_a_vanished_list_of_the_wrong_shape_is_not_ours(self) -> None:
        text = run_record_to_json(replace(COMPLETE_RUN, vanished=("x",)))
        self.assertIsNone(parse_run_record(text.replace('"x"', "7").encode()))


if __name__ == "__main__":
    unittest.main()

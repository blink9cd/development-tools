#!/usr/bin/env python3
"""A status read that ran out of time is slow, never a problem: exit 75 when it is alone.

Each read status waits for (launchd's answer, the manifest, iCloud's upload state) is made
late through the runner's own signal, first alone and then beside a real problem, which keeps
its own code. A launchctl that itself exits 124 is an answer, so it is told apart.
"""

from __future__ import annotations

import subprocess
import threading
import unittest
from dataclasses import replace
from pathlib import Path

import _cli_case as cc
import _fixtures as fx
from _status_case import HEALTHY, SKIPPED_RUN, TAKEN, text_of

import backup_fs
import backup_icloud as bi
import backup_launchd as bl
import backup_proc
import backup_status as bs
import launchd_agent
from backup_promote import read_manifest_or_late

#: Every read that can be late, as the facts carry it.
LATE = {
    "agent": replace(HEALTHY, agent=bs.AGENT_TIMED_OUT),
    "manifest": replace(HEALTHY, newest_manifest=None, manifest_timed_out=True),
    "upload": replace(HEALTHY, upload=bi.UPLOAD_TIMED_OUT),
}


class SignalTests(unittest.TestCase):
    def test_only_the_runners_own_timeout_reads_as_one(self) -> None:
        code, _, _ = backup_proc.run_cmd(["sleep", "5"], None, 0.2)
        self.assertTrue(backup_proc.ran_out(code))
        # The same number from a command that did answer.
        code, _, _ = backup_proc.run_cmd(["sh", "-c", "exit 124"], None, 30.0)
        self.assertEqual(code, backup_proc.TIMEOUT_RC)
        self.assertFalse(backup_proc.ran_out(code))

    def test_the_host_launchctl_lets_a_timeout_through(self) -> None:
        waiter = bl.Waiter(clock=lambda: 0.0, sleep=lambda seconds: None)
        for code, late in ((backup_proc.TIMEOUT_RC, True), (124, False)):
            with self.subTest(late=late):
                runner = fx.FakeRunner({"launchctl": lambda argv: (code, "", "")})
                ctl = bl.host_launchctl(runner, cc.FIXTURE_UID, waiter)
                reading = launchd_agent.print_service(ctl, bl.LABEL)
                self.assertIs(reading.timed_out, late)
                state = bs.AGENT_TIMED_OUT if late else bs.AGENT_UNKNOWN
                self.assertEqual(bl.agent_reading(ctl).state, state)

    def test_the_host_launchctl_names_the_bound_that_ran_out(self) -> None:
        waiter = bl.Waiter(clock=lambda: 0.0, sleep=lambda seconds: None)
        route = {"launchctl": lambda argv: (backup_proc.TIMEOUT_RC, "", "")}
        ctl = bl.host_launchctl(fx.FakeRunner(route), cc.FIXTURE_UID, waiter)
        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            ctl.run(["launchctl", "print"], 7.0)
        self.assertEqual(raised.exception.timeout, 7.0)


class LateReadTests(unittest.TestCase):
    def test_a_late_manifest_says_what_was_not_checked(self) -> None:
        """The manifest names the files to ask iCloud about, so without it none are."""
        facts = replace(HEALTHY, newest_manifest=None, manifest_timed_out=True)
        text = "\n".join(bs.judge(facts).lines)
        self.assertIn("its files' upload was not checked", text)

    def test_a_manifest_read_past_its_bound_is_told_from_a_failed_one(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def hang(path: Path) -> bytes:
            release.wait(30.0)
            return b""

        def fail(path: Path) -> bytes:
            raise OSError("unreadable")

        path = Path("/opt/fixture")
        with self.assertRaises(backup_fs.ReadTimedOut):
            backup_fs.read_bytes_or_late(path, 0.05, reader=hang)
        self.assertIsNone(backup_fs.read_bytes_or_late(path, 5.0, reader=fail))
        self.assertIsNone(backup_fs.read_bytes_bounded(path, 0.05, reader=hang))

    def test_the_manifest_reader_refuses_a_missing_file_as_a_failure(self) -> None:
        self.assertIsNone(read_manifest_or_late(Path("/opt/none/MANIFEST.json"), 5.0))

    def test_an_upload_query_past_its_bound_is_told_from_a_failed_one(self) -> None:
        for code, expected in (
            (backup_proc.TIMEOUT_RC, bi.UPLOAD_TIMED_OUT),
            (124, bi.UPLOAD_UNREADABLE),
            (1, bi.UPLOAD_UNREADABLE),
        ):
            with self.subTest(expected=expected, code=code):
                runner = fx.FakeRunner({"osascript": lambda argv: (code, "", "")})
                self.assertEqual(bi.read_upload([Path("/opt/a")], run=runner), expected)


class JudgeLateTests(unittest.TestCase):
    def test_the_exit_is_the_shared_one(self) -> None:
        self.assertEqual(bs.EXIT_TIMED_OUT, launchd_agent.EXIT_TIMED_OUT)

    def test_a_late_read_alone_exits_75_and_says_so(self) -> None:
        for name, facts in LATE.items():
            with self.subTest(name):
                verdict = bs.judge(facts)
                self.assertEqual(verdict.code, bs.EXIT_TIMED_OUT)
                self.assertIn("not read in time", verdict.lines[0])
                self.assertEqual(len(verdict.lines), 1)

    def test_a_real_problem_beside_a_late_read_keeps_its_code(self) -> None:
        for name, facts in LATE.items():
            with self.subTest(name):
                verdict = bs.judge(replace(facts, now=TAKEN + bs.STALE_AFTER))
                self.assertEqual(verdict.code, bs.EXIT_ATTENTION)
                self.assertIn("36 h old", verdict.lines[0])
                self.assertIn("not read in time", text_of(verdict))

    def test_an_unjudged_destination_beside_a_late_read_stays_unjudged(self) -> None:
        verdict = bs.judge(replace(LATE["agent"], last_run=None))
        self.assertEqual(verdict.code, bs.EXIT_UNJUDGED)

    def test_notes_follow_a_late_read(self) -> None:
        facts = replace(LATE["agent"], last_run=SKIPPED_RUN, other_machines=1)
        verdict = bs.judge(facts)
        self.assertEqual((verdict.code, len(verdict.lines)), (bs.EXIT_TIMED_OUT, 2))


class SlowStatusCliTests(cc.CliCase):
    def test_each_late_read_exits_75_through_the_cli(self) -> None:
        self.write_plist()
        self.assertEqual(self.main("--mode", "run"), 0)
        for command in ("launchctl", "osascript"):
            with self.subTest(command):
                runner = self.fake_runner()
                runner.routes[command] = lambda argv: (backup_proc.TIMEOUT_RC, "", "")
                host = self.host(runner)
                self.assertEqual(self.main("--mode", "status", host=host), 75)
                self.assertIn("not read in time", self.err.getvalue())
                self.assertEqual(self.out.getvalue(), "")

    def test_a_late_manifest_is_carried_into_the_facts(self) -> None:
        self.write_plist()
        self.assertEqual(self.main("--mode", "run"), 0)

        def late(path: Path, timeout: float) -> "bytes | None":
            raise backup_fs.ReadTimedOut

        facts = bs.gather_facts(
            destination=self.destination,
            state=self.state(),
            keep=7,
            agent=bs.AGENT_LOADED,
            now=cc.START,
            home=self.tree.home,
            run=self.fake_runner(),
            machine=cc.MACHINE,
            read_bounded=late,
        )
        self.assertIsNone(facts.newest_manifest)
        self.assertTrue(facts.manifest_timed_out)


if __name__ == "__main__":
    unittest.main()

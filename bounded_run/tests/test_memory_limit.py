"""``memory_limit=``, end to end: a real child that allocates past its bound is killed and raises.

Nothing in the live classes is faked: the children are real interpreters allocating and touching
real memory, the bound is enforced by the platform (watchdog on macOS/Linux, kernel job object
with IOCP on Windows), and the kill is the module's own tree kill.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "live_pid_guard"))

import bounded_run
import boundedrun_memory
import boundedrun_winjob
import live_pid_guard

_MIB = 1024 * 1024

#: The allocator fixture: chunks of touched memory, one stdout line per chunk.
_ALLOC = Path(__file__).resolve().parent.parent / "samples" / "alloc_child.py"

#: A bound far past anything here should take, so a breach is told apart from a timeout.
_GENEROUS_TIMEOUT = 120.0

#: The orphan test's bound: past it, the run raises TimeoutExpired, which is how a walk that
#: missed the orphan fails, so it is kept short of the generous one to fail promptly.
_ORPHAN_TIMEOUT = 30.0

#: How long a killed grandchild may take to disappear from the process table.
_GONE_SECONDS = 10.0

#: The platforms whose memory bound these live tests exercise.
_READABLE = sys.platform in ("darwin", "linux", "win32")


def _alloc_argv(*, total_mib: int, hold: float = 0.0, pid_file: str = "") -> list[str]:
    """The allocator, as a child argv, allocating *total_mib* then holding it *hold* seconds."""
    argv = [sys.executable, str(_ALLOC), "--total-mib", str(total_mib)]
    argv += ["--hold-seconds", str(hold)]
    return argv + (["--pid-file", pid_file] if pid_file else [])


def _await_gone(pid: int) -> bool:
    """Poll until *pid* is gone or :data:`_GONE_SECONDS` pass; whether it went."""
    return live_pid_guard.gone_within(pid, _GONE_SECONDS)


@contextlib.contextmanager
def _pid_files(count: int) -> Iterator[list[Path]]:
    """*count* pid-file paths; any allocator they name that is still alive is killed after."""
    with tempfile.TemporaryDirectory() as tmp:
        paths = [Path(tmp) / f"alloc{index}.pid" for index in range(count)]
        try:
            yield paths
        finally:
            for path in paths:
                live_pid_guard.kill_unless_seen_gone(path, seen_gone=False)


@unittest.skipUnless(
    _READABLE, "memory_limit= is supported on macOS, Linux, and Windows"
)
class LiveBreachTests(unittest.TestCase):
    """A child allocating past its bound is killed, and the call raises instead of returning."""

    def test_a_breach_raises_with_the_peak_and_partial_output(self) -> None:
        limit = 256 * _MIB
        started = time.monotonic()
        with (
            _pid_files(1) as (pid_file,),
            self.assertRaises(bounded_run.MemoryLimitExceeded) as caught,
        ):
            argv = _alloc_argv(total_mib=2048, hold=60.0, pid_file=str(pid_file))
            try:
                bounded_run.run_bounded(
                    argv, timeout=_GENEROUS_TIMEOUT, memory_limit=limit
                )
            finally:
                pid = int(pid_file.read_text(encoding="utf-8"))
                self.assertTrue(_await_gone(pid), "the allocator survived its breach")
        elapsed = time.monotonic() - started
        error = caught.exception
        self.assertIsInstance(error, subprocess.SubprocessError)
        self.assertNotIsInstance(error, subprocess.TimeoutExpired)
        self.assertEqual(error.limit, limit)
        self.assertGreater(error.peak, 0 if sys.platform == "win32" else limit)
        self.assertLess(error.peak, 2048 * _MIB, "killed before it finished allocating")
        self.assertLess(
            elapsed, _GENEROUS_TIMEOUT / 2, "raised by the bound, not the clock"
        )
        self.assertIn("allocated", error.stdout or "")
        self.assertNotIn("done", error.stdout or "")
        self.assertEqual(error.cmd, argv)

    def test_the_bytes_entry_point_raises_the_same_way(self) -> None:
        with self.assertRaises(bounded_run.MemoryLimitExceeded) as caught:
            bounded_run.run_bounded_bytes(
                _alloc_argv(total_mib=2048),
                timeout=_GENEROUS_TIMEOUT,
                memory_limit=256 * _MIB,
            )
        self.assertGreater(
            caught.exception.peak, 0 if sys.platform == "win32" else 256 * _MIB
        )
        self.assertIn(b"allocated", caught.exception.output or b"")

    def test_a_child_well_under_its_bound_completes_normally(self) -> None:
        result = bounded_run.run_bounded(
            _alloc_argv(total_mib=128),
            timeout=_GENEROUS_TIMEOUT,
            memory_limit=4096 * _MIB,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("done", result.stdout)

    def test_the_sum_over_a_tree_trips_the_bound_and_kills_every_member(self) -> None:
        # Two siblings under a parent, each holding 192 MiB: neither alone crosses 320 MiB,
        # so only a bound over the whole tree can raise here.
        with _pid_files(2) as pid_files:
            sib0 = _alloc_argv(total_mib=192, hold=60.0, pid_file=str(pid_files[0]))
            sib1 = _alloc_argv(total_mib=192, hold=60.0, pid_file=str(pid_files[1]))
            parent = (
                "import subprocess; "
                f"p0 = subprocess.Popen({sib0!r}); "
                f"p1 = subprocess.Popen({sib1!r}); "
                "p0.wait(); p1.wait()"
            )
            with self.assertRaises(bounded_run.MemoryLimitExceeded) as caught:
                bounded_run.run_bounded(
                    [sys.executable, "-c", parent],
                    timeout=_GENEROUS_TIMEOUT,
                    memory_limit=320 * _MIB,
                )
            self.assertGreater(
                caught.exception.peak, 0 if sys.platform == "win32" else 320 * _MIB
            )
            pids = [int(path.read_text(encoding="utf-8")) for path in pid_files]
            self.assertTrue(all(_await_gone(pid) for pid in pids), "a sibling survived")

    def test_a_grandchild_orphaned_in_the_childs_group_is_counted_and_killed(
        self,
    ) -> None:
        # The parent starts the allocator and exits at once: on POSIX the grandchild stays
        # in the child's process group, and on Windows it stays in the child's job object.
        with _pid_files(1) as (pid_file,):
            grandchild = _alloc_argv(total_mib=1024, hold=60.0, pid_file=str(pid_file))
            parent = f"import subprocess; subprocess.Popen({grandchild!r})"
            with self.assertRaises(bounded_run.MemoryLimitExceeded) as caught:
                bounded_run.run_bounded(
                    [sys.executable, "-c", parent],
                    timeout=_ORPHAN_TIMEOUT,
                    memory_limit=256 * _MIB,
                )
            self.assertGreater(
                caught.exception.peak, 0 if sys.platform == "win32" else 256 * _MIB
            )
            pid = int(pid_file.read_text(encoding="utf-8"))
            self.assertTrue(_await_gone(pid), "the orphaned grandchild survived")

    def test_a_watchdog_that_cannot_start_kills_and_reaps_the_child(self) -> None:
        # The child would otherwise run on, unwatched and unregistered, after the call raised.
        failure = RuntimeError("can't start new thread")
        started: list[int] = []

        def refuse_to_start(_watchdog: object) -> None:
            started.extend(bounded_run.live_pids())
            raise failure

        killed: list[int] = []

        def kill(pid: int) -> None:
            killed.append(pid)
            bounded_run.kill_tree(pid)

        watchdog_cls = (
            boundedrun_winjob.WinJobMemoryWatchdog
            if sys.platform == "win32"
            else boundedrun_memory.MemoryWatchdog
        )
        with (
            mock.patch.object(watchdog_cls, "start", refuse_to_start),
            self.assertRaises(RuntimeError) as caught,
        ):
            bounded_run.run_bounded(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                timeout=_GENEROUS_TIMEOUT,
                kill_tree_fn=kill,
                memory_limit=256 * _MIB,
            )
        self.assertIs(caught.exception, failure)
        self.assertEqual(len(started), 1)
        self.assertEqual(killed, started)
        self.assertTrue(_await_gone(started[0]), "the child survived")


class RefusalTests(unittest.TestCase):
    """Every bad memory_limit is refused before anything is spawned."""

    def _assert_refused_unspawned(self, limit: object, platform: str) -> str:
        """Run with *limit* on *platform*; assert ValueError and no Popen; the message."""
        with (
            mock.patch.object(sys, "platform", platform),
            mock.patch.object(subprocess, "Popen") as popen,
            self.assertRaises(ValueError) as caught,
        ):
            bounded_run.run_bounded(
                ["true"],
                timeout=1.0,
                memory_limit=limit,  # type: ignore[arg-type]  # the bad values are the point
            )
        popen.assert_not_called()
        return str(caught.exception)

    def test_zero_negative_and_non_int_limits_are_refused(self) -> None:
        for limit in (0, -1, 1.5, "1024", True):
            with self.subTest(limit=limit):
                self._assert_refused_unspawned(limit, "darwin")

    def test_windows_accepts_a_positive_limit(self) -> None:
        bound = boundedrun_memory.memory_bound(256 * _MIB, "win32")
        assert bound is not None
        self.assertEqual(bound.limit, 256 * _MIB)
        self.assertIsNone(bound.reader)

    def test_a_platform_with_no_reader_refuses(self) -> None:
        message = self._assert_refused_unspawned(256 * _MIB, "sunos5")
        self.assertIn("sunos5", message)

    def test_the_bytes_entry_point_refuses_before_spawning(self) -> None:
        with (
            mock.patch.object(subprocess, "Popen") as popen,
            self.assertRaises(ValueError),
        ):
            bounded_run.run_bounded_bytes(["true"], timeout=1.0, memory_limit=0)
        popen.assert_not_called()


class NoLimitTests(unittest.TestCase):
    """Without memory_limit, no watchdog starts and nothing changes."""

    def test_no_watchdog_starts_without_a_limit(self) -> None:
        with mock.patch.object(boundedrun_memory, "MemoryWatchdog") as watchdog:
            result = bounded_run.run_bounded(
                [sys.executable, "-c", "print('hi')"], timeout=_GENEROUS_TIMEOUT
            )
        watchdog.assert_not_called()
        self.assertEqual(result.stdout, "hi\n")


if __name__ == "__main__":
    unittest.main()

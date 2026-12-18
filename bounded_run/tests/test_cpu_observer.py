"""What a run's child spent on the CPU: ``cpu_observer=``, read from the reap's own rusage.

A caller timing a child on a loaded machine (a fuzz harness replaying a corpus while every core
is busy) sees wall time that is mostly waiting for a core. The CPU seconds the child used are
the figure that does not move with load, and the kernel hands them over only at the reap
(``wait4``), which ``bounded_run`` does internally. ``CpuObserver`` carries them out of a run
without changing what the run returns.

The live tests run real children: the figure only exists at the process boundary.
"""

from __future__ import annotations

import gc
import os
import subprocess
import sys
import time
import types
import unittest
import weakref
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bounded_run
import boundedrun_cpu

#: Bound on a live run here: far past what each takes, so only a hang reaches it.
_LIVE_TIMEOUT = 60.0

#: CPU seconds each burning child spends: long enough to measure, short enough to keep.
_BURN_SECONDS = 0.3

#: Slack on the upper bound: process start and interpreter import are CPU too.
_SLACK_SECONDS = 1.0

#: What the hanging child prints once its burn is done, before it sleeps.
_BURNED = "burned"

#: The hanging child's timeout: far past its burn even on a heavily loaded machine, and far
#: short of its sleep, so the timeout kill is what ends it.
_HANG_TIMEOUT = 10.0

#: A child that spins on the CPU (not sleeping) until its own CPU clock passes the burn.
_BURNS_CPU = f"import time\nwhile time.process_time() < {_BURN_SECONDS}:\n    pass\n"

#: A child that runs a CPU-burning grandchild, waits for it, and burns nothing itself.
_WAITS_FOR_A_BURNING_GRANDCHILD = (
    "import subprocess, sys\n"
    f"subprocess.run([sys.executable, '-c', {_BURNS_CPU!r}], check=True)\n"
)

#: A child that burns, then sleeps far past the run's timeout, so the kill ends it.
_BURNS_THEN_HANGS = _BURNS_CPU + (f"print({_BURNED!r}, flush=True)\ntime.sleep(60)\n")

#: The memory limit the growing child passes: far below what it touches.
_MEMORY_LIMIT = 64 * 1024 * 1024

#: A child that burns, then writes 8 MiB at a time until the watchdog kills it.
_BURNS_THEN_GROWS = _BURNS_CPU + (
    "held = []\n"
    "while True:\n"
    "    held.append(b'x' * (8 * 1024 * 1024))\n"
    "    time.sleep(0.01)\n"
)


#: Skips a test where ``os.wait4`` does not exist, the only place the figure is read.
_posix_only = unittest.skipUnless(hasattr(os, "wait4"), "os.wait4 is POSIX-only")


class CpuObserverShapeTests(unittest.TestCase):
    def test_starts_unread(self) -> None:
        self.assertIsNone(bounded_run.CpuObserver().seconds)

    def test_no_observer_installs_nothing(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            boundedrun_cpu.observe_reap(proc, None)
            self.assertNotIn("_try_wait", vars(proc))
        finally:
            proc.wait(timeout=_LIVE_TIMEOUT)

    def test_a_popen_without_the_reap_seam_is_left_unread(self) -> None:
        class _NoSeam:
            pid = 1

        observer = bounded_run.CpuObserver()
        boundedrun_cpu.observe_reap(_NoSeam(), observer)  # type: ignore[arg-type]
        self.assertIsNone(observer.seconds)

    def test_a_poll_that_reaps_nothing_records_nothing(self) -> None:
        # A WNOHANG look at a child still running returns pid 0; only the reap records.
        observer = bounded_run.CpuObserver()
        usage = types.SimpleNamespace(ru_utime=0.25, ru_stime=0.5)
        answers = iter([(0, 0, usage), (42, 9, usage)])

        def fake_wait4(pid: int, options: int) -> tuple[int, int, object]:
            return next(answers)

        try_wait = boundedrun_cpu._reaping_with_rusage(42, fake_wait4, observer)
        self.assertEqual(try_wait(1), (0, 0))
        self.assertIsNone(observer.seconds)
        self.assertEqual(try_wait(0), (42, 9))
        self.assertEqual(observer.seconds, 0.75)

    @_posix_only
    def test_this_python_still_reaps_through_the_seam(self) -> None:
        # The hook rides Popen's private _try_wait: a CPython that renames it turns every
        # observer silently unread, so its disappearance must fail here first.
        self.assertTrue(callable(getattr(subprocess.Popen, "_try_wait", None)))


@_posix_only
class LiveCpuTests(unittest.TestCase):
    def test_a_burning_child_reports_its_cpu_seconds(self) -> None:
        observer = bounded_run.CpuObserver()
        started = time.monotonic()
        result = bounded_run.run_bounded(
            [sys.executable, "-c", _BURNS_CPU],
            timeout=_LIVE_TIMEOUT,
            cpu_observer=observer,
        )
        wall = time.monotonic() - started
        self.assertEqual(result.returncode, 0)
        assert observer.seconds is not None
        self.assertGreaterEqual(observer.seconds, _BURN_SECONDS)
        self.assertLess(observer.seconds, wall + _SLACK_SECONDS)

    def test_the_bytes_run_reports_it_too(self) -> None:
        observer = bounded_run.CpuObserver()
        result = bounded_run.run_bounded_bytes(
            [sys.executable, "-c", _BURNS_CPU],
            timeout=_LIVE_TIMEOUT,
            cpu_observer=observer,
        )
        self.assertEqual(result.returncode, 0)
        assert observer.seconds is not None
        self.assertGreaterEqual(observer.seconds, _BURN_SECONDS)

    def test_the_figure_includes_a_waited_for_grandchild(self) -> None:
        # Measured on macOS: wait4's rusage for the child folds in every descendant
        # the child itself reaped, so a wrapper (nice, caffeinate, sandbox-exec) that waits for
        # the real program reports the program's CPU, not its own near-zero.
        observer = bounded_run.CpuObserver()
        result = bounded_run.run_bounded(
            [sys.executable, "-c", _WAITS_FOR_A_BURNING_GRANDCHILD],
            timeout=_LIVE_TIMEOUT,
            cpu_observer=observer,
        )
        self.assertEqual(result.returncode, 0)
        assert observer.seconds is not None
        self.assertGreaterEqual(observer.seconds, _BURN_SECONDS)

    def test_a_timed_out_child_reports_what_it_spent_before_the_kill(self) -> None:
        observer = bounded_run.CpuObserver()
        with self.assertRaises(subprocess.TimeoutExpired) as raised:
            bounded_run.run_bounded(
                [sys.executable, "-c", _BURNS_THEN_HANGS],
                timeout=_HANG_TIMEOUT,
                cpu_observer=observer,
            )
        # The burn finished before the kill, so the figure must hold all of it.
        self.assertIn(_BURNED, raised.exception.output or "")
        assert observer.seconds is not None
        self.assertGreaterEqual(observer.seconds, _BURN_SECONDS)

    def test_a_child_killed_over_its_memory_limit_reports_it_too(self) -> None:
        observer = bounded_run.CpuObserver()
        with self.assertRaises(bounded_run.MemoryLimitExceeded):
            bounded_run.run_bounded(
                [sys.executable, "-c", _BURNS_THEN_GROWS],
                timeout=_LIVE_TIMEOUT,
                memory_limit=_MEMORY_LIMIT,
                cpu_observer=observer,
            )
        assert observer.seconds is not None
        self.assertGreaterEqual(observer.seconds, _BURN_SECONDS)

    def test_a_hooked_popen_is_freed_without_the_cycle_collector(self) -> None:
        # The hook is stored on the Popen itself, so it must hold nothing that leads back to
        # it: a cycle would keep every observed Popen (and its pipes) alive until a gc pass.
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        boundedrun_cpu.observe_reap(proc, bounded_run.CpuObserver())
        proc.wait(timeout=_LIVE_TIMEOUT)
        freed = weakref.ref(proc)
        gc.disable()
        try:
            del proc
            self.assertIsNone(freed())
        finally:
            gc.enable()

    def test_a_child_reaped_elsewhere_is_left_unread(self) -> None:
        # Reaped behind Popen's back: CPython's own ECHILD handling (returncode 0) stands,
        # and there is no rusage to report.
        observer = bounded_run.CpuObserver()
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        boundedrun_cpu.observe_reap(proc, observer)
        os.waitpid(proc.pid, 0)
        self.assertEqual(proc.wait(timeout=_LIVE_TIMEOUT), 0)
        self.assertIsNone(observer.seconds)

    def test_no_observer_changes_nothing(self) -> None:
        result = bounded_run.run_bounded(
            [sys.executable, "-c", "print('ok')"], timeout=_LIVE_TIMEOUT
        )
        self.assertEqual((result.returncode, result.stdout), (0, "ok\n"))


if __name__ == "__main__":
    unittest.main()

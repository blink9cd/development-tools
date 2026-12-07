"""A stream's deadline, once its child has ended: a finished run is never timed out late.

The deadline thread kills the tree when the timeout passes, since a blocking read takes no
timeout. A child that already wrote its whole stdout, closed stderr and exited has nothing
left to bound, so a caller still inside the ``with`` past the deadline must not see that
finished run killed or reported timed out. Each test waits on observable signals (the read's
end, the stderr drain's end, the child's exit, the deadline thread's end), never on a sleep.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bounded_run

#: A deadline short enough to pass inside the ``with``, long enough for a child to finish.
_DEADLINE = 2.0

#: The bound on each wait for a signal: far past any of them here.
_SIGNAL_SECONDS = 15.0

#: The poll interval of the non-reaping exit wait.
_POLL_SECONDS = 0.01

#: Seconds a child left to sleep would outlive its deadline: far past any kill here.
_SLEEP = 30


def _python(code: str) -> list[str]:
    """This interpreter, running *code*."""
    return [sys.executable, "-c", code]


#: ``os.waitid``, where this interpreter has it: not on Windows, nor on macOS before 3.13.
#: Read with getattr, as are its constants, since typeshed declares them per platform.
_WAITID: Callable[[int, int, int], object] | None = getattr(os, "waitid", None)


def _wait_exited_unreaped(pid: int) -> None:
    """Poll, without reaping, until child *pid* has exited; AssertionError past the bound."""
    assert _WAITID is not None  # the one test calling this is skipped without it
    flags = int(getattr(os, "WEXITED")) | int(getattr(os, "WNOHANG"))
    flags |= int(getattr(os, "WNOWAIT"))
    deadline = time.monotonic() + _SIGNAL_SECONDS
    while time.monotonic() < deadline:
        if _WAITID(int(getattr(os, "P_PID")), pid, flags) is not None:
            return
        time.sleep(_POLL_SECONDS)
    raise AssertionError(f"child {pid} never exited")


def _join(test: unittest.TestCase, thread: threading.Thread | None) -> None:
    """Join a stream's watcher thread under the bound, failing *test* if it outlives it."""
    assert thread is not None  # both watchers start on entry
    thread.join(timeout=_SIGNAL_SECONDS)
    test.assertFalse(thread.is_alive(), "the thread outlived its bound")


class FinishedRunTests(unittest.TestCase):
    """A run that ended before its deadline stays a clean run, however late the caller leaves."""

    def _assert_clean_past_deadline(self, settle: str) -> None:
        """Read a finished child to its end, wait out the deadline, leave; assert it is clean.

        *settle* says how the child's exit is awaited before the deadline: ``reaped`` through
        its own ``Popen``, or ``unreaped``, so the deadline thread meets an exited child that
        nothing has reaped yet.
        """
        with bounded_run.stream_bounded(
            _python("print('hi')"), timeout=_DEADLINE
        ) as stream:
            self.assertEqual(stream.read(64).strip(), b"hi")
            self.assertEqual(stream.read(64), b"")
            _join(self, stream._drain)
            if settle == "reaped":
                stream._child().wait(timeout=_SIGNAL_SECONDS)
            else:
                _wait_exited_unreaped(stream.pid)
            _join(self, stream._guard)  # the deadline has now passed
        self.assertEqual(stream.returncode, 0)
        self.assertFalse(stream._timed_out)

    def test_a_reaped_child_is_not_timed_out_by_a_late_deadline(self) -> None:
        self._assert_clean_past_deadline("reaped")

    @unittest.skipUnless(
        _WAITID is not None, "a non-reaping wait needs os.waitid on this platform"
    )
    def test_an_exited_unreaped_child_is_not_timed_out_by_a_late_deadline(
        self,
    ) -> None:
        self._assert_clean_past_deadline("unreaped")


class UnfinishedRunTests(unittest.TestCase):
    """A child still running at its deadline is killed, though its pipes have both closed."""

    def test_a_child_that_closed_both_pipes_is_still_killed_at_its_deadline(
        self,
    ) -> None:
        code = f"import os, time; os.close(1); os.close(2); time.sleep({_SLEEP})"
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            with bounded_run.stream_bounded(_python(code), timeout=_DEADLINE) as stream:
                self.assertEqual(stream.read(64), b"")
                _join(self, stream._drain)
                _join(self, stream._guard)
                self.assertTrue(stream._timed_out)
        self.assertLess(time.monotonic() - started, _DEADLINE + _SIGNAL_SECONDS)
        self.assertIsNotNone(stream.returncode)
        self.assertNotEqual(stream.returncode, 0)


class _InterruptedLock:
    """A kill lock whose wait is interrupted, as Ctrl-C lands while a deadline kill holds it."""

    def __enter__(self) -> None:
        raise KeyboardInterrupt

    def __exit__(self, *_exc: object) -> None:
        """Never reached: the wait never ends in the lock being held."""


def _kill_leftover(stream: bounded_run.BoundedStream) -> None:
    """Kill and reap a child a failed ending left behind, so a red test leaks nothing."""
    child = stream._child()
    if child.returncode is None:
        child.kill()
        child.wait(timeout=_SIGNAL_SECONDS)


class InterruptedLockTests(unittest.TestCase):
    """An interrupt while the ending waits for the kill lock still reaps and releases."""

    def test_an_interrupt_waiting_on_the_kill_lock_reaps_and_releases(self) -> None:
        stream = bounded_run.stream_bounded(
            _python(f"import time; time.sleep({_SLEEP})"), timeout=_SLEEP * 4
        )
        stream.__enter__()
        self.addCleanup(_kill_leftover, stream)
        stream._kill_lock = _InterruptedLock()  # type: ignore[assignment]  # the interrupt
        with self.assertRaises(KeyboardInterrupt):
            stream.__exit__(None, None, None)
        self.assertTrue(stream._stopped.is_set(), "the deadline was left armed")
        self.assertIsNotNone(stream.returncode, "the leader was never reaped")
        self.assertNotIn(stream.pid, bounded_run.live_pids())


if __name__ == "__main__":  # pragma: no cover - run by the gate's discovery
    unittest.main()

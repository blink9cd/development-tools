"""A stream never reaps its child while a memory watchdog kill could be under way.

Once the leader is reaped its pid is free for reuse, so a watchdog kill still under way then
could reach a stranger. The stream therefore reaps either after the watchdog is stopped, or
while holding the watchdog's kills (``MemoryWatchdog.kills_held``). A recording stand-in for
the watchdog observes the child's reap state at each of those moments, through the same
*unreaped* callable the real watchdog checks before each kill.
"""

from __future__ import annotations

import subprocess
import sys
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bounded_run
import boundedrun_memory

#: A bound far past anything here should take.
_GENEROUS_TIMEOUT = 120.0

#: A deadline a sleeping child outlives.
_SHORT_TIMEOUT = 1.0

#: A limit no child here comes near.
_LIMIT = 1024 * 1024 * 1024

#: The platforms with a memory reader.
_READABLE = sys.platform in ("darwin", "linux")


class _RecordingWatchdog:
    """A watchdog stand-in that records whether the child was reaped at each guarded moment.

    ``reaped_while_held`` is set when a reap happened inside :meth:`kills_held`;
    ``reaped_at_stop`` is the reap state at the first :meth:`stop`.
    """

    instances: list[_RecordingWatchdog] = []

    def __init__(
        self, *_args: object, unreaped: Callable[[], bool], **_kwargs: object
    ) -> None:
        self._unreaped = unreaped
        self.breached = False
        self.error: Exception | None = None
        self.kill_error: Exception | None = None
        self.peak = 0
        self.reaped_while_held = False
        self.reaped_at_stop: bool | None = None
        _RecordingWatchdog.instances.append(self)

    def start(self) -> None:
        """Nothing to poll: the stand-in only records."""

    def stop(self) -> None:
        if self.reaped_at_stop is None:
            self.reaped_at_stop = not self._unreaped()

    @contextmanager
    def kills_held(self) -> Iterator[None]:
        before = self._unreaped()
        yield
        if before and not self._unreaped():
            self.reaped_while_held = True


@unittest.skipUnless(_READABLE, "a memory reader exists on macOS and Linux only")
class ReapOrderTests(unittest.TestCase):
    """Each ending reaps only where no watchdog kill can be under way."""

    def setUp(self) -> None:
        _RecordingWatchdog.instances.clear()
        patcher = mock.patch.object(
            boundedrun_memory, "MemoryWatchdog", _RecordingWatchdog
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _assert_guarded_reap(self) -> None:
        """The one watchdog saw the reap inside its held kills, or saw none before its stop."""
        (watchdog,) = _RecordingWatchdog.instances
        self.assertTrue(
            watchdog.reaped_while_held or watchdog.reaped_at_stop is False,
            "the child was reaped while a watchdog kill could still begin",
        )

    def test_a_stream_read_to_its_end_reaps_under_the_watchdog_guard(self) -> None:
        code = "import os, time; os.close(1); time.sleep(0.2)"
        with bounded_run.stream_bounded(
            [sys.executable, "-c", code],
            timeout=_GENEROUS_TIMEOUT,
            memory_limit=_LIMIT,
        ) as stream:
            self.assertEqual(stream.read(64), b"")
        self.assertEqual(stream.returncode, 0)
        self._assert_guarded_reap()

    def test_a_leader_running_on_past_the_deadline_is_killed_then_reaped(
        self,
    ) -> None:
        # stdout closes at once, so the ending starts waiting well before the deadline,
        # which then passes inside its watched wait.
        code = "import os, time; os.close(1); time.sleep(30)"
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            with bounded_run.stream_bounded(
                [sys.executable, "-c", code],
                timeout=_SHORT_TIMEOUT,
                memory_limit=_LIMIT,
            ) as stream:
                self.assertEqual(stream.read(64), b"")
        self.assertLess(time.monotonic() - started, _GENEROUS_TIMEOUT / 4)
        self.assertIsNotNone(stream.returncode)
        self._assert_guarded_reap()

    def test_a_stream_left_early_stops_the_watchdog_before_its_reap(self) -> None:
        code = "import sys, time; print('hi', flush=True); time.sleep(30)"
        with bounded_run.stream_bounded(
            [sys.executable, "-c", code],
            timeout=_GENEROUS_TIMEOUT,
            memory_limit=_LIMIT,
        ) as stream:
            self.assertEqual(stream.read(3), b"hi\n")
        self.assertIsNotNone(stream.returncode)
        self._assert_guarded_reap()


if __name__ == "__main__":  # pragma: no cover - run by the gate's discovery
    unittest.main()

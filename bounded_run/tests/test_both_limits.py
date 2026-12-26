#!/usr/bin/env python3
"""bounded_run with an output limit and a memory limit at once: each error stays its own.

The two drains (the POSIX watchdog's and the Windows job's) are run on every host with a
watchdog that has already reached its verdict, so their order is fixed; the live runs then use
this host's own.
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, cast
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bounded_run
import boundedrun_capture
import boundedrun_memory
import boundedrun_winjob

_LIMIT = 1 << 20
_MEMORY = 100 << 20
_FAR = 60.0
_FLOOD = "import sys\nwhile True: sys.stdout.buffer.write(b'x' * 65536)\n"
_HOG = "import time\nheld = bytearray(b'x' * (300 << 20))\ntime.sleep(60)\n"


class _Decided:
    """A memory watchdog that has reached its verdict."""

    def __init__(self, breached: bool = False, error: Exception | None = None) -> None:
        self.breached = breached
        self.error = error
        self.kill_error: Exception | None = None
        self.peak = 7
        self.stops = 0

    def start(self) -> None:
        """Nothing to start."""

    def stop(self) -> None:
        """Count it."""
        self.stops += 1


def _flooded() -> tuple[str, str]:
    """A drain that reached the output limit."""
    raise bounded_run.OutputLimitExceeded(["cmd"], _LIMIT, "out", "err")


def _watched(watchdog: _Decided) -> tuple[str, str]:
    """The POSIX drain of a flood, under *watchdog*."""
    with mock.patch.object(
        boundedrun_memory, "MemoryWatchdog", lambda *_a, **_k: watchdog
    ):
        return boundedrun_memory.drain_watched(
            4242, ["cmd"], _MEMORY, mock.Mock(), mock.Mock(), _flooded, mock.Mock()
        )


def _winjob(watchdog: _Decided) -> tuple[str, str]:
    """The Windows drain of a flood, under *watchdog*."""
    made = cast(boundedrun_winjob.WinJobMemoryWatchdog, watchdog)
    return boundedrun_winjob.drain_winjob(
        lambda: made, ["cmd"], _MEMORY, _flooded, mock.Mock()
    )


class VerdictTest(unittest.TestCase):
    """What a run that reached the output limit raises, by what the watchdog found."""

    def test_the_output_limit_alone_keeps_its_own_error(self) -> None:
        for drain in (_watched, _winjob):
            with self.subTest(drain=drain.__name__):
                watchdog = _Decided()
                with self.assertRaises(bounded_run.OutputLimitExceeded) as raised:
                    drain(watchdog)
                self.assertEqual(raised.exception.limit, _LIMIT)
                self.assertGreater(watchdog.stops, 0)

    def test_a_memory_breach_is_never_lost_to_it(self) -> None:
        """A breach always raises its own error, as it does beside a timeout."""
        for drain in (_watched, _winjob):
            with self.subTest(drain=drain.__name__):
                with self.assertRaises(bounded_run.MemoryLimitExceeded) as raised:
                    drain(_Decided(breached=True))
                error = raised.exception
                self.assertEqual((error.limit, error.peak), (_MEMORY, 7))
                self.assertEqual((error.stdout, error.stderr), ("out", "err"))

    def test_nor_is_a_watch_that_failed(self) -> None:
        for drain in (_watched, _winjob):
            with self.subTest(drain=drain.__name__):
                with self.assertRaises(bounded_run.MemoryWatchFailed) as raised:
                    drain(_Decided(error=OSError("unreadable")))
                self.assertEqual(raised.exception.stdout, "out")

    def test_the_output_error_is_an_os_error_with_no_number_and_its_own_reason(
        self,
    ) -> None:
        """A caller that prints an `OSError`'s reason gets the message, not a field of it."""
        error = bounded_run.OutputLimitExceeded(["cmd"], _LIMIT, "out", "err")
        self.assertIsNone(error.errno)
        self.assertIsNone(error.filename)
        self.assertEqual(error.strerror, str(error))
        self.assertIn(f"output limit of {_LIMIT} bytes", str(error))
        self.assertNotIn("cmd", repr(error))

    def test_neither_error_is_a_kind_of_the_other(self) -> None:
        output, memory = (
            bounded_run.OutputLimitExceeded,
            bounded_run.MemoryLimitExceeded,
        )
        self.assertFalse(issubclass(output, memory) or issubclass(memory, output))


class LiveTest(unittest.TestCase):
    """Real children, both limits set, on this host's own watchdog."""

    def setUp(self) -> None:
        for name, value in (
            ("CONFINED_OUTPUT_BYTES", _LIMIT),
            ("CONFINER", sys.executable),
            ("GRACE_SECONDS", 1.0),
        ):
            self.enterContext(mock.patch.object(boundedrun_capture, name, value))

    def run_both(self, script: str, **more: Any) -> None:
        """Run *script* under both limits."""
        argv = [sys.executable, "-c", script]
        bounded_run.run_bounded(argv, timeout=_FAR, memory_limit=_MEMORY, **more)

    def test_a_flood_names_the_output_limit(self) -> None:
        for _ in range(5):
            with self.assertRaises(bounded_run.OutputLimitExceeded):
                self.run_both(_FLOOD)

    def test_a_quiet_hog_names_the_memory_limit(self) -> None:
        with self.assertRaises(bounded_run.MemoryLimitExceeded):
            self.run_both(_HOG)

    def test_a_watchdog_that_cannot_start_leaves_no_unlimited_read(self) -> None:
        """The child is then killed and drained once more, by the reader that has the limit."""
        pids: list[int] = []
        raw = mock.patch.object(
            subprocess.Popen, "communicate", side_effect=AssertionError("unlimited")
        )
        for kind in (
            boundedrun_memory.MemoryWatchdog,
            boundedrun_winjob.WinJobMemoryWatchdog,
        ):
            self.enterContext(
                mock.patch.object(kind, "start", side_effect=RuntimeError("no thread"))
            )
        try:
            with raw, self.assertRaisesRegex(RuntimeError, "no thread"):
                self.run_both(_FLOOD, kill_tree_fn=pids.append)
        finally:
            for pid in set(pids):
                bounded_run.kill_tree(pid)
        self.assertTrue(pids)


if __name__ == "__main__":
    unittest.main()

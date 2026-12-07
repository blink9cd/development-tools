"""A stream left early whose tree kill raised: the caller is told, never left guessing.

Leaving a stream before the end kills its tree. A tree kill that raises falls back to killing
the child alone, so a descendant may survive it; the caller must hear of that, as the error
itself after a clean body, or as a note on the body's own exception, which still wins.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bounded_run

#: A bound far past anything here should take.
_GENEROUS_TIMEOUT = 120.0

#: A child that writes three bytes and then sleeps far past any kill here.
_WRITE_THEN_SLEEP = [
    sys.executable,
    "-c",
    "import sys, time; sys.stdout.buffer.write(b'abc'); sys.stdout.flush(); "
    "time.sleep(30)",
]


class _Refusal:
    """A tree kill that always raises *error*, recording each pid it was asked for."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.asked: list[int] = []

    def __call__(self, pid: int) -> None:
        self.asked.append(pid)
        raise self.error


class EarlyLeaveKillErrorTests(unittest.TestCase):
    """The kill error of an early leave is surfaced, and the child alone is still ended."""

    def test_a_clean_early_leave_raises_the_kill_error(self) -> None:
        refusal = _Refusal(OSError("no process table"))
        with self.assertRaises(OSError) as caught:
            with bounded_run.stream_bounded(
                _WRITE_THEN_SLEEP, timeout=_GENEROUS_TIMEOUT, kill_tree_fn=refusal
            ) as stream:
                self.assertEqual(stream.read(3), b"abc")
        self.assertIs(caught.exception, refusal.error)
        self.assertEqual(refusal.asked, [stream.pid])
        self.assertIsNotNone(stream.returncode, "the child alone was not killed")

    def test_a_body_error_still_wins_and_carries_the_kill_error_as_a_note(
        self,
    ) -> None:
        refusal = _Refusal(OSError("no process table"))
        failure = LookupError("the caller's own")
        with self.assertRaises(LookupError) as caught:
            with bounded_run.stream_bounded(
                _WRITE_THEN_SLEEP, timeout=_GENEROUS_TIMEOUT, kill_tree_fn=refusal
            ) as stream:
                raise failure
        self.assertIs(caught.exception, failure)
        notes = getattr(failure, "__notes__", [])
        self.assertEqual(len(notes), 1)
        self.assertIn("no process table", notes[0])
        self.assertIsNotNone(stream.returncode)

    def test_a_clean_early_leave_whose_kill_worked_raises_nothing(self) -> None:
        with bounded_run.stream_bounded(
            _WRITE_THEN_SLEEP, timeout=_GENEROUS_TIMEOUT
        ) as stream:
            self.assertEqual(stream.read(3), b"abc")
        self.assertIsNotNone(stream.returncode)


if __name__ == "__main__":  # pragma: no cover - run by the gate's discovery
    unittest.main()

#!/usr/bin/env python3
"""bounded_run's output limit: a confined child cannot make the caller hold what it prints.

A flood ends the child and its tree and raises ``OutputLimitExceeded``, on either stream and
through both entry points; output under the limit is returned whole, exactly as an unlimited
run returns it. The confined runs here go through a stand-in for ``sandbox-exec`` that only
starts its command, so they behave the same on every platform; one live test uses the real one.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent.parent / "live_pid_guard")
)

import bounded_run
import boundedrun_capture
import live_pid_guard

#: A limit small enough to pass in an instant, and larger than any pipe holds.
_LIMIT = 1 << 20
_FAR = 60.0

_FLOOD = "import sys\nout = sys.{0}.buffer\nwhile True: out.write(b'x' * 65536)\n"


def _python(script: str, *args: str) -> list[str]:
    """This interpreter running *script*."""
    return [sys.executable, "-c", script, *args]


class _Limited(unittest.TestCase):
    """Every command here counts as confined, under a limit of ``_LIMIT`` bytes."""

    def setUp(self) -> None:
        self.enterContext(
            mock.patch.object(boundedrun_capture, "CONFINED_OUTPUT_BYTES", _LIMIT)
        )
        self.enterContext(
            mock.patch.object(boundedrun_capture, "CONFINER", sys.executable)
        )


class FloodTest(_Limited):
    """A child that prints past the limit is stopped, and the run says why."""

    def test_a_flood_on_either_stream_is_stopped_and_named(self) -> None:
        for stream in ("stdout", "stderr"):
            for run in (bounded_run.run_bounded, bounded_run.run_bounded_bytes):
                argv = _python(_FLOOD.format(stream))
                with self.subTest(stream=stream, run=run.__name__):
                    began = time.monotonic()
                    with self.assertRaises(bounded_run.OutputLimitExceeded) as raised:
                        run(argv, timeout=_FAR)
                    self.assertLess(time.monotonic() - began, _FAR / 2)
                    error = raised.exception
                    self.assertIn(f"output limit of {_LIMIT} bytes", str(error))
                    self.assertEqual((error.cmd, error.limit), (argv, _LIMIT))
                    kept = error.stdout if stream == "stdout" else error.stderr
                    assert kept is not None
                    self.assertEqual(len(kept), boundedrun_capture.KEPT_BYTES)
                    self.assertEqual(bounded_run.live_pids(), ())

    def test_both_streams_share_the_one_limit(self) -> None:
        script = (
            "import sys\n"
            "for out in (sys.stdout.buffer, sys.stderr.buffer):\n"
            "    out.write(b'x' * int(sys.argv[1])); out.flush()\n"
        )
        with self.assertRaises(bounded_run.OutputLimitExceeded):
            bounded_run.run_bounded(_python(script, str(_LIMIT * 2 // 3)), timeout=_FAR)

    def test_it_is_neither_a_timeout_nor_missed_by_a_handler_of_a_run_that_failed(
        self,
    ) -> None:
        kind = bounded_run.OutputLimitExceeded
        self.assertFalse(issubclass(kind, subprocess.TimeoutExpired))
        self.assertTrue(issubclass(kind, OSError))
        self.assertTrue(issubclass(kind, subprocess.SubprocessError))

    def test_the_whole_tree_goes_with_it(self) -> None:
        with tempfile.TemporaryDirectory() as made:
            pid_file = Path(made) / "pid"
            script = (
                "import subprocess, sys\n"
                "kid = subprocess.Popen([sys.executable, '-c',"
                " 'import time; time.sleep(120)'])\n"
                "open(sys.argv[1], 'w').write(str(kid.pid))\n"
            ) + _FLOOD.format("stdout")
            with self.assertRaises(bounded_run.OutputLimitExceeded):
                bounded_run.run_bounded(_python(script, str(pid_file)), timeout=_FAR)
            pid = int(pid_file.read_text())
            self.assertTrue(live_pid_guard.gone_within(pid, 10.0))

    def test_a_kill_that_fails_still_returns_and_names_the_limit(self) -> None:
        pids: list[int] = []
        self.enterContext(mock.patch.object(boundedrun_capture, "GRACE_SECONDS", 0.2))
        try:
            with self.assertRaises(bounded_run.OutputLimitExceeded):
                bounded_run.run_bounded(
                    _python(_FLOOD.format("stdout")),
                    timeout=_FAR,
                    kill_tree_fn=pids.append,
                )
        finally:
            for pid in pids:
                bounded_run.kill_tree(pid)

    def test_asked_again_it_says_the_same_and_never_kills_a_reaped_child(self) -> None:
        """Once reaped, the child's pid may be another process's."""
        killed: list[int] = []

        def kill(pid: int) -> None:
            killed.append(pid)
            bounded_run.kill_tree(pid)

        argv = _python(_FLOOD.format("stdout"))
        with subprocess.Popen(
            argv, stdout=subprocess.PIPE, start_new_session=True
        ) as proc:
            child = boundedrun_capture.CappedChild(proc, argv, _LIMIT, kill)
            for _ in range(2):
                with self.assertRaises(bounded_run.OutputLimitExceeded):
                    child.communicate(timeout=_FAR)
        self.assertEqual(killed, [proc.pid])

    def test_with_a_memory_limit_it_is_still_the_output_that_is_named(self) -> None:
        with self.assertRaises(bounded_run.OutputLimitExceeded):
            bounded_run.run_bounded(
                _python(_FLOOD.format("stderr")), timeout=_FAR, memory_limit=4 << 30
            )

    def test_the_caller_never_holds_much_more_than_the_limit(self) -> None:
        held: list[int] = []
        real = boundedrun_capture.CappedChild._take

        def take(
            child: boundedrun_capture.CappedChild, kept: bytearray, data: bytes
        ) -> None:
            real(child, kept, data)
            held.append(sum(len(each) for each in child.kept))

        with mock.patch.object(boundedrun_capture.CappedChild, "_take", take):
            with self.assertRaises(bounded_run.OutputLimitExceeded):
                bounded_run.run_bounded(_python(_FLOOD.format("stdout")), timeout=_FAR)
        self.assertLessEqual(max(held), _LIMIT)


class UnderTheLimitTest(_Limited):
    """Under it, a run gives exactly what an unlimited one does."""

    def test_output_just_under_the_limit_is_whole(self) -> None:
        script = "import sys; n = int(sys.argv[1]); sys.{0}.write('y' * n)"
        for stream in ("stdout", "stderr"):
            with self.subTest(stream=stream):
                done = bounded_run.run_bounded(
                    _python(script.format(stream), str(_LIMIT)), timeout=_FAR
                )
                self.assertEqual(done.returncode, 0)
                self.assertEqual(getattr(done, stream), "y" * _LIMIT)

    def test_text_bytes_input_and_exit_code_are_as_without_one(self) -> None:
        script = (
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(data[::-1] + b'a\\r\\nb\\rc\\xff\\n')\n"
            "sys.stderr.write('err')\n"
            "sys.exit(3)\n"
        )
        text = "h\u00e9llo" * 50_000
        runs: list[Callable[[], object]] = [
            lambda: vars(bounded_run.run_bounded(_python(script), timeout=_FAR)),
            lambda: vars(
                bounded_run.run_bounded(_python(script), timeout=_FAR, stdin_text="")
            ),
            lambda: vars(
                bounded_run.run_bounded(
                    _python("import sys; print(sys.stdin.read())"),
                    timeout=_FAR,
                    stdin_text=text,
                )
            ),
            lambda: vars(
                bounded_run.run_bounded_bytes(
                    _python(script), timeout=_FAR, stdin_bytes=b"xyz"
                )
            ),
        ]
        for number, run in enumerate(runs):
            with self.subTest(run=number):
                limited = run()
                with mock.patch.object(boundedrun_capture, "CONFINER", "no such"):
                    self.assertEqual(limited, run())

    def test_a_child_that_never_reads_its_input_does_not_stall_the_run(self) -> None:
        done = bounded_run.run_bounded_bytes(
            _python("import os; os.close(0)"), timeout=_FAR, stdin_bytes=b"x" * _LIMIT
        )
        self.assertEqual(done.returncode, 0)

    def test_a_timeout_is_still_a_timeout_with_what_was_printed(self) -> None:
        script = "import sys, time; print('early', flush=True); time.sleep(60)"
        for clock in (None, time.monotonic):
            with self.subTest(clock=clock):
                with self.assertRaises(subprocess.TimeoutExpired) as raised:
                    bounded_run.run_bounded(_python(script), timeout=1.5, clock=clock)
                self.assertEqual((raised.exception.stdout or "").strip(), "early")

    def test_an_inherited_stderr_is_not_read(self) -> None:
        done = bounded_run.run_bounded(
            _python("print('x')"), timeout=_FAR, inherit_stderr=True
        )
        self.assertEqual((done.stdout.strip(), done.stderr), ("x", ""))

    def test_an_interrupt_during_the_wait_kills_and_reraises(self) -> None:
        with mock.patch.object(
            boundedrun_capture.CappedChild, "_wait", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                bounded_run.run_bounded(_python(_FLOOD.format("stdout")), timeout=_FAR)
        self.assertEqual(bounded_run.live_pids(), ())


class WhichRunsTest(unittest.TestCase):
    """Which commands are limited: the confined ones, however they are wrapped."""

    def test_only_a_confined_command_is(self) -> None:
        limit = boundedrun_capture.output_limit
        confined = ["/usr/bin/sandbox-exec", "-p", "(version 1)", "/bin/ls"]
        self.assertEqual(limit(confined), boundedrun_capture.CONFINED_OUTPUT_BYTES)
        self.assertEqual(limit(["nice", "-n", "10", *confined]), limit(confined))
        self.assertIsNone(limit(["/bin/ls", "sandbox-exec"]))

    @unittest.skipUnless(sys.platform == "darwin", "sandbox-exec is macOS's")
    def test_a_real_sandbox_is_limited(self) -> None:
        argv = [
            "/usr/bin/sandbox-exec",
            "-p",
            "(version 1)(allow default)",
            "/usr/bin/yes",
        ]
        with mock.patch.object(boundedrun_capture, "CONFINED_OUTPUT_BYTES", _LIMIT):
            with self.assertRaises(bounded_run.OutputLimitExceeded):
                bounded_run.run_bounded(argv, timeout=_FAR, env=dict(os.environ))


if __name__ == "__main__":
    unittest.main()

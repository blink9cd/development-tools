"""Phase 3 hardening regressions for bounded_run.

Covers stream_bounded resolve_argv, closing pipes and reaping on containment
OSError, pinned ps/taskkill paths, strict newline/ASCII ps parsing,
BoundedStream._tail lock, BaseException job-handle cleanup, memory breach before
check_root, NaN clock guard, and ReqAwareDefaultsFormatter in alloc_child.py.
"""

from __future__ import annotations

import importlib
import io
import math
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "help_formatter"))
sys.path.append(str(Path(__file__).resolve().parent.parent / "samples"))

import bounded_run
import boundedrun_contained
import boundedrun_drain
import boundedrun_kernel32
import boundedrun_memory
import boundedrun_posix_tree
import boundedrun_spawn
import boundedrun_stream
import help_formatter


class StreamResolveArgvTests(unittest.TestCase):
    """BoundedStream.__enter__ resolves argv via resolve_argv without mutating _argv."""

    def test_enter_passes_resolved_argv_to_popen_and_keeps_original_cmd(self) -> None:
        original = ["shim", "--flag"]
        resolved = [r"C:\tools\shim.cmd", "--flag"]
        seen_argv: list[list[str]] = []

        def fake_popen(argv: list[str], **_kw: object) -> object:
            seen_argv.append(list(argv))
            raise FileNotFoundError("stop before real spawn")

        spawn = boundedrun_stream.StreamSpawn(
            cwd=None,
            env={"PATH": "/x"},
            creationflags=0,
            contain=lambda _p: None,
            release=lambda _pid: None,
        )
        stream = boundedrun_stream.BoundedStream(
            original, 5.0, lambda _pid: None, None, spawn
        )
        with (
            mock.patch.object(
                boundedrun_spawn, "resolve_argv", return_value=resolved
            ) as mocked_resolve,
            mock.patch.object(subprocess, "Popen", side_effect=fake_popen),
            self.assertRaises(FileNotFoundError),
        ):
            stream.__enter__()
        mocked_resolve.assert_called_once_with(original, {"PATH": "/x"})
        self.assertEqual(seen_argv, [resolved])
        self.assertEqual(stream._argv, original)


class ContainmentCleanupTests(unittest.TestCase):
    """Containment failure closes pipes, reaps child, and closes job on BaseException."""

    def test_drain_contained_closes_pipes_and_reaps_on_contain_oserror(self) -> None:
        class _FakeProc:
            def __init__(self, *, with_stdin: bool) -> None:
                self.pid = 9001
                self.returncode: int | None = None
                self.stdin = io.BytesIO() if with_stdin else None
                self.stdout = io.BytesIO()
                self.stderr = io.BytesIO()
                self.waited: list[float] = []

            def wait(self, timeout: float | None = None) -> int:
                assert timeout is not None
                self.waited.append(timeout)
                self.returncode = -9
                return -9

        for with_stdin in (True, False):
            with self.subTest(with_stdin=with_stdin):
                proc = _FakeProc(with_stdin=with_stdin)
                released: list[int] = []

                def fail_contain(_p: object) -> None:
                    raise OSError("assign failed")

                with self.assertRaises(OSError):
                    boundedrun_contained.drain_contained(
                        proc,  # type: ignore[arg-type]
                        ["cmd"],
                        5.0,
                        lambda _pid: None,
                        None,
                        None,
                        None,
                        contain=fail_contain,
                        release=released.append,
                    )
                if proc.stdin is not None:
                    self.assertTrue(proc.stdin.closed)
                self.assertTrue(proc.stdout.closed)
                self.assertTrue(proc.stderr.closed)
                self.assertEqual(proc.waited, [boundedrun_drain.KILL_GRACE_SECONDS])
                self.assertEqual(released, [9001])

    def test_contain_closes_job_handle_on_keyboard_interrupt(self) -> None:
        calls: list[str] = []

        class _InterruptApi:
            def create_job(self) -> int:
                calls.append("create_job")
                return 77

            def assign(self, job: int, pid: int) -> None:
                calls.append(f"assign {job} {pid}")
                raise KeyboardInterrupt()

            def resume(self, pid: int) -> None:
                calls.append(f"resume {pid}")

            def terminate(self, job: int) -> None:
                calls.append(f"terminate {job}")

            def close(self, job: int) -> None:
                calls.append(f"close {job}")

        class _FakeChild:
            pid = 4242
            killed = False

            def kill(self) -> None:
                self.killed = True

        child = _FakeChild()
        with self.assertRaises(KeyboardInterrupt):
            bounded_run._contain(child, _InterruptApi())  # type: ignore[arg-type]
        self.assertTrue(child.killed)
        self.assertEqual(calls, ["create_job", "assign 77 4242", "close 77"])


class PosixAndWin32PinningTests(unittest.TestCase):
    """L25: pin absolute ps/taskkill paths and parse ps strictly on LF + ASCII digits."""

    def test_resolve_ps_bin_prefers_absolute_paths_and_falls_back(self) -> None:
        with mock.patch("os.path.isfile", side_effect=lambda p: p == "/bin/ps"):
            self.assertEqual(boundedrun_posix_tree._resolve_ps_bin(), "/bin/ps")
        with mock.patch("os.path.isfile", side_effect=lambda p: p == "/usr/bin/ps"):
            self.assertEqual(boundedrun_posix_tree._resolve_ps_bin(), "/usr/bin/ps")
        with mock.patch("os.path.isfile", return_value=False):
            self.assertEqual(boundedrun_posix_tree._resolve_ps_bin(), "ps")

    def test_taskkill_bin_pins_systemroot_when_present_and_falls_back(self) -> None:
        expected = r"C:\Windows\System32\taskkill.exe"
        with (
            mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=True),
            mock.patch("os.path.isfile", side_effect=lambda p: p == expected),
        ):
            self.assertEqual(boundedrun_kernel32.taskkill_bin(), expected)
        with (
            mock.patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}, clear=True),
            mock.patch("os.path.isfile", return_value=False),
        ):
            self.assertEqual(boundedrun_kernel32.taskkill_bin(), "taskkill")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(boundedrun_kernel32.taskkill_bin(), "taskkill")

    def test_parse_process_table_splits_only_on_lf_and_requires_ascii_digits(
        self,
    ) -> None:
        # Unicode line separator (\u2028) must not split a row; Arabic-Indic digits
        # (\u0662) and signed numbers must be rejected.
        raw = "10 1 10 S\u202820 10 20 S\n\u0662\u0660 1 20 S\n+30 1 30 S\n40 1 40 R\n"
        rows = boundedrun_posix_tree.parse_process_table(raw)
        self.assertEqual(rows, (boundedrun_posix_tree.ProcessRow(40, 1, 40, "R"),))


class WatchdogClockStreamAndSampleTests(unittest.TestCase):
    """L25: breach before check_root, NaN clock guard, _tail lock, and alloc_child formatter."""

    def test_watchdog_kills_breach_before_check_root_can_fail(self) -> None:
        class _BreachingReader:
            def group(self, pid: int) -> int | None:
                return None

            def group_members(self, pgid: int) -> list[int]:
                return []

            def children(self, pid: int) -> list[int]:
                return []

            def footprint(self, pid: int) -> int:
                return 200

        killed: list[int] = []
        watchdog = boundedrun_memory.MemoryWatchdog(
            pid=500,
            limit=100,
            reader=_BreachingReader(),
            kill_tree_fn=killed.append,
            unreaped=lambda: True,
        )
        watchdog._watch()
        self.assertTrue(watchdog.breached)
        self.assertIsNone(watchdog.error)
        self.assertEqual(killed, [500])

    def test_wait_on_clock_rejects_nan_clock_readings(self) -> None:
        class _DummyProc:
            def communicate(
                self, input: object = None, timeout: float | None = None
            ) -> tuple[str, str]:
                raise AssertionError("must not call communicate on NaN clock")

        with self.assertRaises(ValueError):
            boundedrun_drain._wait_on_clock(
                _DummyProc(),  # type: ignore[arg-type]
                None,
                5.0,
                lambda: math.nan,
            )

    def test_bounded_stream_guards_tail_with_a_lock(self) -> None:
        spawn = boundedrun_stream.StreamSpawn(
            cwd=None,
            env=None,
            creationflags=0,
            contain=lambda _p: None,
            release=lambda _pid: None,
        )
        stream = boundedrun_stream.BoundedStream(
            ["true"], 5.0, lambda _pid: None, None, spawn
        )
        self.assertTrue(hasattr(stream, "_tail_lock"))

    def test_alloc_child_uses_req_aware_defaults_formatter(self) -> None:
        alloc_child = importlib.import_module("alloc_child")
        captured: list[object] = []

        def fake_parse_args(self: object) -> object:
            captured.append(getattr(self, "formatter_class", None))
            return object()

        with mock.patch("argparse.ArgumentParser.parse_args", fake_parse_args):
            alloc_child._parse_args()
        self.assertEqual(captured, [help_formatter.ReqAwareDefaultsFormatter])

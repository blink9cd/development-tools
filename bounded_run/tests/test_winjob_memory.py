"""Windows job-object memory enforcement and IOCP breach detection, tested cross-platform.

Every test here runs on any host against a fake job API, pinning the pre-resume IOCP
association order, handle cleanup on every failure path, breach detection even on a fast
breach-and-exit, honest peak reporting, ``TreeObserver`` accounting, and fail-closed errors.
"""

from __future__ import annotations

import queue
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bounded_run
import boundedrun_memory
import boundedrun_winjob

_JOB = 7001
_PORT = 8001
_CHILD_PID = 4242
_LIMIT = 256 * 1024 * 1024
_MSG_NEW_PROCESS = 6
_MSG_JOB_MEMORY_LIMIT = 10


class _FakeChild:
    """Minimal Popen stand-in for containment tests."""

    def __init__(self, pid: int = _CHILD_PID) -> None:
        self.pid = pid
        self.killed = False

    def kill(self) -> None:
        self.killed = True


class _FakeWinJobApi:
    """Job API stand-in with a real FIFO queue acting as the IOCP."""

    def __init__(
        self,
        *,
        fail: str | None = None,
        peak: int = 200 * 1024 * 1024,
        active: int = 1,
        events: list[tuple[int, int] | None | Exception] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._fail = fail
        self._peak = peak
        self._active = active
        self.iocp: queue.Queue[tuple[int, int] | None | Exception] = queue.Queue()
        for item in events or ():
            self.iocp.put(item)

    def _check(self, verb: str, detail: str) -> None:
        self.calls.append(detail)
        if verb == self._fail:
            raise OSError(f"fake failure: {detail}")

    def create_job(self, memory_limit: int | None = None) -> int:
        self._check("create_job", f"create_job {memory_limit}")
        return _JOB

    def create_iocp(self) -> int:
        self._check("create_iocp", "create_iocp")
        return _PORT

    def associate_iocp(self, job: int, port: int, key: int) -> None:
        self._check("associate_iocp", f"associate_iocp {job} {port} {key}")

    def assign(self, job: int, pid: int) -> None:
        self._check("assign", f"assign {job} {pid}")

    def resume(self, pid: int) -> None:
        self._check("resume", f"resume {pid}")

    def terminate(self, job: int) -> None:
        self._check("terminate", f"terminate {job}")

    def close(self, handle: int) -> None:
        self.calls.append(f"close {handle}")

    def wait_iocp(self, port: int, timeout_ms: int) -> tuple[int, int] | None:
        if self._fail == "wait_iocp":
            raise OSError("fake wait_iocp failure")
        try:
            item = self.iocp.get(timeout=max(timeout_ms / 1000.0, 0.001))
        except queue.Empty:
            return None
        if isinstance(item, Exception):
            raise item
        return item

    def post_iocp(self, port: int, msg_id: int, key: int) -> None:
        self.calls.append(f"post_iocp {port} {msg_id} {key}")
        if self._fail == "post_iocp":
            raise OSError("fake post_iocp failure")
        self.iocp.put((msg_id, key))

    def peak_job_memory(self, job: int) -> int:
        self._check("peak_job_memory", f"peak_job_memory {job}")
        return self._peak

    def active_processes(self, job: int) -> int:
        self._check("active_processes", f"active_processes {job}")
        return self._active


class MemoryBoundWin32Tests(unittest.TestCase):
    def test_memory_bound_accepts_win32_with_none_reader(self) -> None:
        observer = bounded_run.TreeObserver()
        bound = boundedrun_memory.memory_bound(_LIMIT, "win32", observer)
        assert bound is not None
        self.assertEqual(bound.limit, _LIMIT)
        self.assertIsNone(bound.reader)
        self.assertIs(bound.observer, observer)


class ContainWithMemoryTests(unittest.TestCase):
    def test_associates_iocp_before_resuming_the_child(self) -> None:
        api, child = _FakeWinJobApi(), _FakeChild()
        job, port = boundedrun_winjob.contain_with_memory(
            child,  # type: ignore[arg-type]
            api,
            _LIMIT,
        )
        self.assertEqual((job, port), (_JOB, _PORT))
        self.assertEqual(
            api.calls,
            [
                f"create_job {_LIMIT}",
                "create_iocp",
                f"associate_iocp {_JOB} {_PORT} {_CHILD_PID}",
                f"assign {_JOB} {_CHILD_PID}",
                f"resume {_CHILD_PID}",
            ],
        )
        self.assertFalse(child.killed)

    def test_failure_at_each_step_kills_child_and_closes_opened_handles(self) -> None:
        expected = {
            "create_job": [f"create_job {_LIMIT}"],
            "create_iocp": [f"create_job {_LIMIT}", "create_iocp", f"close {_JOB}"],
            "associate_iocp": [
                f"create_job {_LIMIT}",
                "create_iocp",
                f"associate_iocp {_JOB} {_PORT} {_CHILD_PID}",
                f"close {_PORT}",
                f"close {_JOB}",
            ],
            "assign": [
                f"create_job {_LIMIT}",
                "create_iocp",
                f"associate_iocp {_JOB} {_PORT} {_CHILD_PID}",
                f"assign {_JOB} {_CHILD_PID}",
                f"close {_PORT}",
                f"close {_JOB}",
            ],
            "resume": [
                f"create_job {_LIMIT}",
                "create_iocp",
                f"associate_iocp {_JOB} {_PORT} {_CHILD_PID}",
                f"assign {_JOB} {_CHILD_PID}",
                f"resume {_CHILD_PID}",
                f"close {_PORT}",
                f"close {_JOB}",
            ],
        }
        for failing, calls in expected.items():
            with self.subTest(failing=failing):
                api, child = _FakeWinJobApi(fail=failing), _FakeChild()
                with self.assertRaises(OSError):
                    boundedrun_winjob.contain_with_memory(
                        child,  # type: ignore[arg-type]
                        api,
                        _LIMIT,
                    )
                self.assertEqual(api.calls, calls)
                self.assertTrue(child.killed)


class WinJobWatchdogTests(unittest.TestCase):
    def test_breach_reads_honest_peak_and_terminates_tree(self) -> None:
        honest_peak = 240 * 1024 * 1024
        api = _FakeWinJobApi(
            peak=honest_peak,
            active=2,
            events=[
                None,
                (_MSG_NEW_PROCESS, _CHILD_PID),
                (_MSG_JOB_MEMORY_LIMIT, _CHILD_PID),
            ],
        )
        observer = bounded_run.TreeObserver()
        killed: list[int] = []
        done = threading.Event()

        def kill(pid: int) -> None:
            killed.append(pid)
            done.set()

        watchdog = boundedrun_winjob.WinJobMemoryWatchdog(
            _CHILD_PID,
            _LIMIT,
            api,
            _JOB,
            _PORT,
            kill,
            interval=0.005,
            observer=observer,
        )
        self.assertEqual(observer.pid, _CHILD_PID)
        watchdog.start()
        self.assertTrue(done.wait(timeout=5.0))
        watchdog.stop()
        watchdog.stop()  # idempotent
        self.assertTrue(watchdog.breached)
        self.assertEqual(watchdog.peak, honest_peak)
        self.assertEqual(killed, [_CHILD_PID])
        self.assertEqual(observer.max_processes, 2)
        self.assertIsNone(watchdog.error)

    def test_fast_breach_and_exit_still_reports_breach_without_killing_reaped_pid(
        self,
    ) -> None:
        honest_peak = 250 * 1024 * 1024
        api = _FakeWinJobApi(
            peak=honest_peak,
            events=[(_MSG_JOB_MEMORY_LIMIT, _CHILD_PID)],
        )
        killed: list[int] = []
        watchdog = boundedrun_winjob.WinJobMemoryWatchdog(
            _CHILD_PID,
            _LIMIT,
            api,
            _JOB,
            _PORT,
            killed.append,
            interval=0.005,
            unreaped=lambda: False,
        )
        watchdog.start()
        watchdog.stop()
        self.assertTrue(watchdog.breached)
        self.assertEqual(watchdog.peak, honest_peak)
        self.assertEqual(killed, [])

    def test_wait_error_fails_closed_and_records_kill_error_if_kill_also_fails(
        self,
    ) -> None:
        read_err = OSError("broken port")
        kill_err = RuntimeError("kill failed")
        api = _FakeWinJobApi(events=[read_err])

        def fail_kill(_pid: int) -> None:
            raise kill_err

        watchdog = boundedrun_winjob.WinJobMemoryWatchdog(
            _CHILD_PID, _LIMIT, api, _JOB, _PORT, fail_kill, interval=0.005
        )
        watchdog.start()
        watchdog.stop()
        self.assertFalse(watchdog.breached)
        self.assertIs(watchdog.error, read_err)
        self.assertIs(watchdog.kill_error, kill_err)

    def test_breach_kill_error_keeps_breached_true(self) -> None:
        kill_err = RuntimeError("kill failed")
        api = _FakeWinJobApi(
            peak=200 * 1024 * 1024,
            events=[(_MSG_JOB_MEMORY_LIMIT, _CHILD_PID)],
        )

        def fail_kill(_pid: int) -> None:
            raise kill_err

        watchdog = boundedrun_winjob.WinJobMemoryWatchdog(
            _CHILD_PID, _LIMIT, api, _JOB, _PORT, fail_kill, interval=0.005
        )
        watchdog.start()
        watchdog.stop()
        self.assertTrue(watchdog.breached)
        self.assertIs(watchdog.error, kill_err)

    def test_kills_held_and_stop_without_start_are_safe(self) -> None:
        api = _FakeWinJobApi(fail="post_iocp")
        watchdog = boundedrun_winjob.WinJobMemoryWatchdog(
            _CHILD_PID, _LIMIT, api, _JOB, _PORT, lambda _pid: None, interval=0.005
        )
        with watchdog.kills_held():
            pass
        watchdog.stop()

    def test_stop_exits_on_timeout_when_post_iocp_fails_and_lock_timeout(self) -> None:
        api = _FakeWinJobApi(fail="post_iocp")
        watchdog = boundedrun_winjob.WinJobMemoryWatchdog(
            _CHILD_PID, _LIMIT, api, _JOB, _PORT, lambda _pid: None, interval=0.005
        )
        watchdog.start()
        with (
            watchdog.kills_held(),
            mock.patch.object(boundedrun_memory, "STOP_JOIN_SECONDS", 0.01),
        ):
            watchdog.stop()
        watchdog._thread.join(timeout=5.0)
        self.assertFalse(watchdog._thread.is_alive())


class DrainWinJobTests(unittest.TestCase):
    def test_clean_drain_returns_streams(self) -> None:
        api = _FakeWinJobApi()
        out, err = boundedrun_winjob.drain_winjob(
            lambda: boundedrun_winjob.WinJobMemoryWatchdog(
                _CHILD_PID, _LIMIT, api, _JOB, _PORT, lambda _pid: None, interval=0.005
            ),
            ["cmd"],
            _LIMIT,
            lambda: ("ok", ""),
            lambda: None,
        )
        self.assertEqual((out, err), ("ok", ""))

    def test_breach_raises_memory_limit_exceeded(self) -> None:
        honest_peak = 210 * 1024 * 1024
        api = _FakeWinJobApi(
            peak=honest_peak, events=[(_MSG_JOB_MEMORY_LIMIT, _CHILD_PID)]
        )
        with self.assertRaises(bounded_run.MemoryLimitExceeded) as caught:
            boundedrun_winjob.drain_winjob(
                lambda: boundedrun_winjob.WinJobMemoryWatchdog(
                    _CHILD_PID,
                    _LIMIT,
                    api,
                    _JOB,
                    _PORT,
                    lambda _pid: None,
                    interval=0.005,
                ),
                ["cmd"],
                _LIMIT,
                lambda: ("partial", "err"),
                lambda: None,
            )
        self.assertEqual(caught.exception.peak, honest_peak)
        self.assertEqual(caught.exception.stdout, "partial")

    def test_timeout_after_breach_raises_memory_limit_exceeded_else_reraises_timeout(
        self,
    ) -> None:
        api = _FakeWinJobApi(
            peak=210 * 1024 * 1024, events=[(_MSG_JOB_MEMORY_LIMIT, _CHILD_PID)]
        )

        def timed_out() -> tuple[str, str]:
            raise subprocess.TimeoutExpired(["cmd"], 1.0, output="p", stderr="e")

        with self.assertRaises(bounded_run.MemoryLimitExceeded) as caught:
            boundedrun_winjob.drain_winjob(
                lambda: boundedrun_winjob.WinJobMemoryWatchdog(
                    _CHILD_PID,
                    _LIMIT,
                    api,
                    _JOB,
                    _PORT,
                    lambda _pid: None,
                    interval=0.005,
                ),
                ["cmd"],
                _LIMIT,
                timed_out,
                lambda: None,
            )
        self.assertEqual(caught.exception.output, "p")

        clean_api = _FakeWinJobApi()
        with self.assertRaises(subprocess.TimeoutExpired):
            boundedrun_winjob.drain_winjob(
                lambda: boundedrun_winjob.WinJobMemoryWatchdog(
                    _CHILD_PID,
                    _LIMIT,
                    clean_api,
                    _JOB,
                    _PORT,
                    lambda _pid: None,
                    interval=0.005,
                ),
                ["cmd"],
                _LIMIT,
                timed_out,
                lambda: None,
            )

    def test_start_failure_abandons_child(self) -> None:
        abandoned: list[bool] = []
        with self.assertRaises(RuntimeError):
            boundedrun_winjob.drain_winjob(
                lambda: (_ for _ in ()).throw(RuntimeError("no thread")),
                ["cmd"],
                _LIMIT,
                lambda: ("", ""),
                lambda: abandoned.append(True),
            )
        self.assertEqual(abandoned, [True])


class RegistryHandleReleaseTests(unittest.TestCase):
    def test_start_contained_with_memory_limit_releases_both_port_and_job(self) -> None:
        api = _FakeWinJobApi()
        child = _FakeChild()
        with (
            mock.patch.dict(bounded_run._JOBS, clear=True),
            mock.patch.dict(bounded_run._JOB_PORTS, clear=True),
            mock.patch.object(bounded_run, "_job_api_factory", lambda: api),
        ):
            bounded_run._start_contained(child, memory_limit=_LIMIT)  # type: ignore[arg-type]
            self.assertIn(_CHILD_PID, bounded_run._JOBS)
            self.assertIn(_CHILD_PID, bounded_run._JOB_PORTS)
            bounded_run._release(_CHILD_PID)
            self.assertNotIn(_CHILD_PID, bounded_run._JOBS)
            self.assertNotIn(_CHILD_PID, bounded_run._JOB_PORTS)
        self.assertEqual(api.calls[-2:], [f"close {_PORT}", f"close {_JOB}"])


if __name__ == "__main__":
    unittest.main()

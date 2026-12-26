"""The kernel32 calls behind the job seam, driven through real ctypes marshaling on any host.

Each fake kernel32 function is a C function pointer built from bounded_run's own signature table,
so the adapter's arguments cross the same argtype conversion they cross on Windows. A wrong
argtype, a structure passed where a handle belongs, or a mis-sized structure fails here, not
only on a Windows host these tests cannot assume.

The expected constants below are restated from the Windows documentation on purpose: they are
the independent reference the module's own constants are checked against.
"""

from __future__ import annotations

import ctypes
import sys
import unittest
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bounded_run
import boundedrun_kernel32

_JOB, _PROCESS, _SNAPSHOT, _THREAD, _PORT = 0x100, 0x200, 0x300, 0x400, 0x500
_CHILD_PID = 4242
_OTHER_PID = 999

#: What each call returns on success. Handles are arbitrary, BOOL calls return TRUE, and
#: ResumeThread returns the previous suspend count: 1 for a thread created suspended.
_SUCCESS: dict[str, int] = {
    "CreateJobObjectW": _JOB,
    "SetInformationJobObject": 1,
    "QueryInformationJobObject": 1,
    "CreateIoCompletionPort": _PORT,
    "GetQueuedCompletionStatus": 1,
    "PostQueuedCompletionStatus": 1,
    "OpenProcess": _PROCESS,
    "AssignProcessToJobObject": 1,
    "CreateToolhelp32Snapshot": _SNAPSHOT,
    "Thread32First": 1,
    "Thread32Next": 1,
    "OpenThread": _THREAD,
    "ResumeThread": 1,
    "TerminateJobObject": 1,
    "CloseHandle": 1,
}

#: Documented Windows structure sizes across x64 (8-byte pointer) and x86 (4-byte pointer).
_PTR_SIZE = ctypes.sizeof(ctypes.c_void_p)
_THREAD_ENTRY_SIZE = 28
_EXTENDED_LIMITS_SIZE = {8: 144, 4: 112}[_PTR_SIZE]
_BASIC_ACCOUNTING_SIZE = 48
_ASSOC_PORT_SIZE = 2 * _PTR_SIZE

_INFO_BASIC_ACCT = 1
_INFO_ASSOC_PORT = 7
_INFO_EXT_LIMITS = 9
_LIMIT_JOB_MEMORY = 0x00000200
_LIMIT_BREAKAWAY = 0x00000800
_ASSIGN_RIGHTS = 0x0101
_SNAP_THREAD = 0x00000004
_SUSPEND_RESUME = 0x0002
_RESUME_FAILED = 0xFFFFFFFF
_EXIT_CODE = 1
_WAIT_TIMEOUT = 258
_FAKE_WINERROR = 5
_ERROR_NO_MORE_FILES = 18


class _FakeKernel32:
    """kernel32 stand-in whose functions are C function pointers from ``_KERNEL32_SIGNATURES``.

    Records every call as ``(name, *args)``, plus each read of the last error, so tests assert
    the order. Nothing is asserted inside a callback: ctypes swallows an exception raised there.
    """

    def __init__(
        self,
        results: Mapping[str, int] | None = None,
        threads: Sequence[tuple[int, int]] = (),
        walk_error: int = _ERROR_NO_MORE_FILES,
        *,
        peak_memory: int = 0,
        active_processes: int = 0,
        iocp_event: tuple[int, int] = (10, _CHILD_PID),
    ) -> None:
        self.calls: list[tuple[object, ...]] = []
        self._results = {**_SUCCESS, **(results or {})}
        self._threads = list(threads)
        self._walk_error = walk_error
        self._peak_memory = peak_memory
        self._active_processes = active_processes
        self._iocp_event = iocp_event
        self._cursor = 0
        impls: dict[str, Callable[..., int]] = {
            name: self._returning(name) for name in _SUCCESS
        }
        impls["SetInformationJobObject"] = self._set_information
        impls["QueryInformationJobObject"] = self._query_information
        impls["GetQueuedCompletionStatus"] = self._get_queued
        impls["Thread32First"] = self._thread_first
        impls["Thread32Next"] = self._thread_next
        self.dll = SimpleNamespace(
            **{
                name: ctypes.CFUNCTYPE(restype, *argtypes)(impls[name])
                for name, restype, argtypes in bounded_run._KERNEL32_SIGNATURES
            }
        )

    def _returning(self, name: str) -> Callable[..., int]:
        def call(*args: object) -> int:
            self.calls.append((name, *args))
            return self._results[name]

        return call

    def _set_information(
        self, job: int, info_class: int, info_ptr: int, size: int
    ) -> int:
        if info_class == _INFO_EXT_LIMITS:
            lim = ctypes.cast(
                info_ptr, ctypes.POINTER(bounded_run._JobExtendedLimits)
            ).contents
            flags = lim.BasicLimitInformation.LimitFlags
            self.calls.append(
                ("SetInfo", job, info_class, flags, lim.JobMemoryLimit, size)
            )
        elif info_class == _INFO_ASSOC_PORT:
            assoc = ctypes.cast(
                info_ptr,
                ctypes.POINTER(boundedrun_kernel32._JobAssociateCompletionPort),
            ).contents
            self.calls.append(
                (
                    "SetInfo",
                    job,
                    info_class,
                    assoc.CompletionKey,
                    assoc.CompletionPort,
                    size,
                )
            )
        else:
            self.calls.append(("SetInfo", job, info_class, size))
        return self._results["SetInformationJobObject"]

    def _query_information(
        self, job: int, info_class: int, info_ptr: int, size: int, _ret_len: object
    ) -> int:
        self.calls.append(("QueryInfo", job, info_class, size))
        if not self._results["QueryInformationJobObject"]:
            return 0
        if info_class == _INFO_EXT_LIMITS:
            lim = ctypes.cast(
                info_ptr, ctypes.POINTER(bounded_run._JobExtendedLimits)
            ).contents
            lim.PeakJobMemoryUsed = self._peak_memory
        elif info_class == _INFO_BASIC_ACCT:
            acct = ctypes.cast(
                info_ptr, ctypes.POINTER(boundedrun_kernel32._JobBasicAccountingInfo)
            ).contents
            acct.ActiveProcesses = self._active_processes
        return 1

    def _get_queued(
        self,
        port: int,
        transferred: ctypes._Pointer[ctypes.c_uint32],
        key: ctypes._Pointer[ctypes.c_size_t],
        _overlapped: object,
        timeout_ms: int,
    ) -> int:
        self.calls.append(("GetQueuedCompletionStatus", port, timeout_ms))
        if not self._results["GetQueuedCompletionStatus"]:
            return 0
        transferred.contents.value = self._iocp_event[0]
        key.contents.value = self._iocp_event[1]
        return 1

    def _thread_first(
        self, snapshot: int, entry: ctypes._Pointer[bounded_run._ThreadEntry32]
    ) -> int:
        self.calls.append(("Thread32First", snapshot, entry.contents.dwSize))
        self._cursor = 0
        return self._emit_thread(entry)

    def _thread_next(
        self, snapshot: int, entry: ctypes._Pointer[bounded_run._ThreadEntry32]
    ) -> int:
        self.calls.append(("Thread32Next", snapshot))
        return self._emit_thread(entry)

    def _emit_thread(self, entry: ctypes._Pointer[bounded_run._ThreadEntry32]) -> int:
        if self._cursor == len(self._threads):
            return 0
        thread_id, owner = self._threads[self._cursor]
        entry.contents.th32ThreadID = thread_id
        entry.contents.th32OwnerProcessID = owner
        self._cursor += 1
        return 1

    def last_error(self) -> OSError:
        self.calls.append(("last_error",))
        error = OSError(_FAKE_WINERROR, "fake last error")
        setattr(error, "winerror", self._walk_error)
        return error

    def api(self) -> bounded_run._KernelJobApi:
        return bounded_run._KernelJobApi(self.dll, self.last_error)  # type: ignore[arg-type]

    def names(self) -> list[object]:
        return [call[0] for call in self.calls]


class LayoutTests(unittest.TestCase):
    def test_structures_have_the_documented_windows_sizes(self) -> None:
        self.assertEqual(ctypes.sizeof(bounded_run._ThreadEntry32), _THREAD_ENTRY_SIZE)
        self.assertEqual(
            ctypes.sizeof(bounded_run._JobExtendedLimits), _EXTENDED_LIMITS_SIZE
        )
        self.assertEqual(
            ctypes.sizeof(boundedrun_kernel32._JobBasicAccountingInfo),
            _BASIC_ACCOUNTING_SIZE,
        )
        self.assertEqual(
            ctypes.sizeof(boundedrun_kernel32._JobAssociateCompletionPort),
            _ASSOC_PORT_SIZE,
        )


class CreateJobTests(unittest.TestCase):
    def test_allows_explicit_breakaway_and_returns_the_job(self) -> None:
        kernel = _FakeKernel32()
        self.assertEqual(kernel.api().create_job(), _JOB)
        expected = [
            ("CreateJobObjectW", None, None),
            (
                "SetInfo",
                _JOB,
                _INFO_EXT_LIMITS,
                _LIMIT_BREAKAWAY,
                0,
                _EXTENDED_LIMITS_SIZE,
            ),
        ]
        self.assertEqual(kernel.calls, expected)

    def test_memory_limit_sets_job_memory_flag_and_limit_bytes(self) -> None:
        limit = 256 * 1024 * 1024
        kernel = _FakeKernel32()
        self.assertEqual(kernel.api().create_job(memory_limit=limit), _JOB)
        flags = _LIMIT_BREAKAWAY | _LIMIT_JOB_MEMORY
        expected = [
            ("CreateJobObjectW", None, None),
            ("SetInfo", _JOB, _INFO_EXT_LIMITS, flags, limit, _EXTENDED_LIMITS_SIZE),
        ]
        self.assertEqual(kernel.calls, expected)

    def test_a_null_job_raises_the_last_error(self) -> None:
        kernel = _FakeKernel32({"CreateJobObjectW": 0})
        with self.assertRaisesRegex(OSError, "fake last error"):
            kernel.api().create_job()
        self.assertEqual(kernel.names(), ["CreateJobObjectW", "last_error"])

    def test_a_refused_limit_reads_the_error_before_closing_the_job(self) -> None:
        kernel = _FakeKernel32({"SetInformationJobObject": 0})
        with self.assertRaisesRegex(OSError, "fake last error"):
            kernel.api().create_job()
        self.assertEqual(
            kernel.names(), ["CreateJobObjectW", "SetInfo", "last_error", "CloseHandle"]
        )
        self.assertEqual(kernel.calls[-1], ("CloseHandle", _JOB))


class IocpAndQueryTests(unittest.TestCase):
    def test_create_and_associate_iocp_marshal_documented_arguments(self) -> None:
        kernel = _FakeKernel32()
        port = kernel.api().create_iocp()
        self.assertEqual(port, _PORT)
        kernel.api().associate_iocp(_JOB, port, _CHILD_PID)
        expected = [
            ("CreateIoCompletionPort", bounded_run._INVALID_HANDLE_VALUE, None, 0, 1),
            ("SetInfo", _JOB, _INFO_ASSOC_PORT, _CHILD_PID, _PORT, _ASSOC_PORT_SIZE),
        ]
        self.assertEqual(kernel.calls, expected)

    def test_create_and_associate_iocp_raise_last_error_on_failure(self) -> None:
        with self.assertRaisesRegex(OSError, "fake last error"):
            _FakeKernel32({"CreateIoCompletionPort": 0}).api().create_iocp()
        with self.assertRaisesRegex(OSError, "fake last error"):
            _FakeKernel32({"SetInformationJobObject": 0}).api().associate_iocp(
                _JOB, _PORT, _CHILD_PID
            )

    def test_wait_iocp_returns_event_timeout_none_or_raises_other_error(self) -> None:
        kernel = _FakeKernel32(iocp_event=(10, _CHILD_PID))
        self.assertEqual(kernel.api().wait_iocp(_PORT, 20), (10, _CHILD_PID))
        timed_out = _FakeKernel32(
            {"GetQueuedCompletionStatus": 0}, walk_error=_WAIT_TIMEOUT
        )
        self.assertIsNone(timed_out.api().wait_iocp(_PORT, 20))
        failed = _FakeKernel32(
            {"GetQueuedCompletionStatus": 0}, walk_error=_FAKE_WINERROR
        )
        with self.assertRaisesRegex(OSError, "fake last error"):
            failed.api().wait_iocp(_PORT, 20)

    def test_post_iocp_marshals_message_and_key(self) -> None:
        kernel = _FakeKernel32()
        kernel.api().post_iocp(_PORT, 0, _CHILD_PID)
        self.assertEqual(
            kernel.calls, [("PostQueuedCompletionStatus", _PORT, 0, _CHILD_PID, None)]
        )

    def test_peak_job_memory_and_active_processes_query_the_job(self) -> None:
        kernel = _FakeKernel32(peak_memory=123_456_789, active_processes=3)
        self.assertEqual(kernel.api().peak_job_memory(_JOB), 123_456_789)
        self.assertEqual(kernel.api().active_processes(_JOB), 3)
        expected = [
            ("QueryInfo", _JOB, _INFO_EXT_LIMITS, _EXTENDED_LIMITS_SIZE),
            ("QueryInfo", _JOB, _INFO_BASIC_ACCT, _BASIC_ACCOUNTING_SIZE),
        ]
        self.assertEqual(kernel.calls, expected)

    def test_failed_queries_raise_last_error(self) -> None:
        with self.assertRaisesRegex(OSError, "fake last error"):
            _FakeKernel32({"QueryInformationJobObject": 0}).api().peak_job_memory(_JOB)
        with self.assertRaisesRegex(OSError, "fake last error"):
            _FakeKernel32({"QueryInformationJobObject": 0}).api().active_processes(_JOB)


class AssignTests(unittest.TestCase):
    def test_opens_the_child_with_the_rights_assignment_needs_and_closes_it(
        self,
    ) -> None:
        kernel = _FakeKernel32()
        kernel.api().assign(_JOB, _CHILD_PID)
        self.assertEqual(
            kernel.calls,
            [
                ("OpenProcess", _ASSIGN_RIGHTS, 0, _CHILD_PID),
                ("AssignProcessToJobObject", _JOB, _PROCESS),
                ("CloseHandle", _PROCESS),
            ],
        )

    def test_a_failed_call_raises_and_closes_only_what_was_opened(self) -> None:
        expected = {
            "OpenProcess": ["OpenProcess", "last_error"],
            "AssignProcessToJobObject": [
                "OpenProcess",
                "AssignProcessToJobObject",
                "last_error",
                "CloseHandle",
            ],
        }
        for failing, names in expected.items():
            with self.subTest(failing=failing):
                kernel = _FakeKernel32({failing: 0})
                with self.assertRaisesRegex(OSError, "fake last error"):
                    kernel.api().assign(_JOB, _CHILD_PID)
                self.assertEqual(kernel.names(), names)


class ResumeTests(unittest.TestCase):
    def test_resumes_only_the_childs_threads_and_closes_every_handle(self) -> None:
        kernel = _FakeKernel32(threads=[(11, _OTHER_PID), (12, _CHILD_PID)])
        kernel.api().resume(_CHILD_PID)
        self.assertEqual(
            kernel.calls,
            [
                ("CreateToolhelp32Snapshot", _SNAP_THREAD, 0),
                ("Thread32First", _SNAPSHOT, _THREAD_ENTRY_SIZE),
                ("Thread32Next", _SNAPSHOT),
                ("Thread32Next", _SNAPSHOT),
                ("last_error",),
                ("CloseHandle", _SNAPSHOT),
                ("OpenThread", _SUSPEND_RESUME, 0, 12),
                ("ResumeThread", _THREAD),
                ("CloseHandle", _THREAD),
            ],
        )

    def test_each_failure_raises_and_closes_only_what_was_opened(self) -> None:
        walk = [
            "CreateToolhelp32Snapshot",
            "Thread32First",
            "Thread32Next",
            "last_error",
            "CloseHandle",
        ]
        fake_error, no_thread = "fake last error", "no thread found"
        cases: dict[str, tuple[dict[str, int], int, list[str], str]] = {
            "no snapshot": (
                {"CreateToolhelp32Snapshot": bounded_run._INVALID_HANDLE_VALUE},
                _CHILD_PID,
                ["CreateToolhelp32Snapshot", "last_error"],
                fake_error,
            ),
            "no thread of the child": ({}, _OTHER_PID, walk, no_thread),
            "thread not opened": (
                {"OpenThread": 0},
                _CHILD_PID,
                [*walk, "OpenThread", "last_error"],
                fake_error,
            ),
            "thread not resumed": (
                {"ResumeThread": _RESUME_FAILED},
                _CHILD_PID,
                [*walk, "OpenThread", "ResumeThread", "last_error", "CloseHandle"],
                fake_error,
            ),
        }
        for case, (results, owner, names, message) in cases.items():
            with self.subTest(case=case):
                kernel = _FakeKernel32(results, threads=[(12, owner)])
                with self.assertRaisesRegex(OSError, message):
                    kernel.api().resume(_CHILD_PID)
                self.assertEqual(kernel.names(), names)

    def test_a_walk_that_fails_midway_raises_its_own_error(self) -> None:
        kernel = _FakeKernel32(threads=[(12, _CHILD_PID)], walk_error=_FAKE_WINERROR)
        with self.assertRaisesRegex(OSError, "fake last error"):
            kernel.api().resume(_CHILD_PID)
        expected = [
            "CreateToolhelp32Snapshot",
            "Thread32First",
            "Thread32Next",
            "last_error",
            "CloseHandle",
        ]
        self.assertEqual(kernel.names(), expected)


class TerminateAndCloseTests(unittest.TestCase):
    def test_terminate_kills_the_job_with_taskkills_exit_code(self) -> None:
        kernel = _FakeKernel32()
        kernel.api().terminate(_JOB)
        self.assertEqual(kernel.calls, [("TerminateJobObject", _JOB, _EXIT_CODE)])

    def test_a_refused_terminate_raises_the_last_error(self) -> None:
        kernel = _FakeKernel32({"TerminateJobObject": 0})
        with self.assertRaisesRegex(OSError, "fake last error"):
            kernel.api().terminate(_JOB)
        self.assertEqual(kernel.names(), ["TerminateJobObject", "last_error"])

    def test_close_closes_the_job_handle(self) -> None:
        kernel = _FakeKernel32()
        kernel.api().close(_JOB)
        self.assertEqual(kernel.calls, [("CloseHandle", _JOB)])


class WindowsBindingTests(unittest.TestCase):
    def test_the_last_error_reader_returns_an_oserror(self) -> None:
        if sys.platform != "win32":
            self.skipTest("kernel32's last error exists only on Windows")
        self.assertIsInstance(bounded_run._last_windows_error(), OSError)


if __name__ == "__main__":
    unittest.main()

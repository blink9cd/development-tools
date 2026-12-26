"""Windows job-object API, IOCP memory-breach watcher, and pre-resume containment.

Private to ``bounded_run``: it sits in that tool's own ``src/`` folder, so nothing outside the
tool folder imports it. Its name carries the tool's prefix, so it cannot shadow another tool's
module on ``sys.path``.

Why this sits apart
-------------------
``bounded_run.py`` and ``boundedrun_memory.py`` both sit near the 500-line file-length cap.
Keeping the kernel32 job adapter, pre-resume IOCP wiring, and IOCP memory-limit watcher here
keeps every module to a reviewable length while letting every part run cross-platform against
marshaled C function pointers or fake job APIs.

How Windows memory bounds work
------------------------------
Windows enforces ``memory_limit=`` in the kernel via ``JOB_OBJECT_LIMIT_JOB_MEMORY`` on the
child's job object. An I/O Completion Port (IOCP) is associated with the job *before* the
suspended child is resumed, so even a 1 ms breach-and-exit posts
``JOB_OBJECT_MSG_JOB_MEMORY_LIMIT`` (10) to the FIFO queue ahead of any stop sentinel. On a
breach, the watcher queries ``PeakJobMemoryUsed`` honestly from the job object and terminates
the job tree immediately.

Entry point assumptions
-----------------------
Imported by ``bounded_run``, ``boundedrun_contained``, and ``boundedrun_stream``, with this
``src/`` already on ``sys.path``. Standard library only, and importable on every host.
"""

from __future__ import annotations

import contextlib
import ctypes
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from typing import Protocol, TypeVar

import boundedrun_memory
from boundedrun_capture import OutputLimitExceeded
from boundedrun_kernel32 import (
    _JobAssociateCompletionPort,
    _JobBasicAccountingInfo,
    _JobExtendedLimits,
    _ThreadEntry32,
)

# Documented Win32 job-object and IOCP constants, none exported by subprocess.
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_JOB_OBJECT_ASSOCIATE_COMPLETION_PORT_INFORMATION = 7
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

#: Kernel-enforced commit limit across every process in the job.
_JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200

#: Lets a descendant that explicitly asks for CREATE_BREAKAWAY_FROM_JOB leave the job.
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800

#: Job notification posted to the IOCP when a commit crosses JobMemoryLimit.
_JOB_OBJECT_MSG_JOB_MEMORY_LIMIT = 10

#: Sentinel posted by stop() to wake GetQueuedCompletionStatus behind any kernel messages.
_STOP_MSG_ID = 0

_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_ERROR_NO_MORE_FILES = 18
_WAIT_TIMEOUT = 258

#: PROCESS_SET_QUOTA | PROCESS_TERMINATE: the rights AssignProcessToJobObject requires.
_ASSIGN_RIGHTS = 0x0100 | 0x0001

#: Failure values: ResumeThread's (DWORD)-1, and INVALID_HANDLE_VALUE as c_void_p returns it.
_RESUME_THREAD_FAILED = 0xFFFFFFFF
_INVALID_HANDLE_VALUE = 2 ** (8 * ctypes.sizeof(ctypes.c_void_p)) - 1

#: The exit code a job kill gives its members: the one ``taskkill /F`` gave them.
_TERMINATED_EXIT_CODE = 1

_Stream = TypeVar("_Stream", str, bytes)
_KillTreeFn = Callable[[int], None]


class _JobApi(Protocol):
    """Core job-object operations containment needs, each raising OSError."""

    def create_job(self) -> int:
        """Create an empty job and return its handle."""

    def assign(self, job: int, pid: int) -> None:
        """Put process *pid* in *job*."""

    def resume(self, pid: int) -> None:
        """Resume the suspended process *pid*."""

    def terminate(self, job: int) -> None:
        """Terminate every process in *job*."""

    def close(self, job: int) -> None:
        """Close the handle to *job*."""


class _WinJobMemoryApi(_JobApi, Protocol):
    """Extended job-object operations needed for Windows ``memory_limit=`` and IOCP."""

    def create_job(self, memory_limit: int | None = None) -> int:
        """Create a job, optionally bounded by *memory_limit* bytes."""

    def create_iocp(self) -> int:
        """Create a standalone I/O Completion Port and return its handle."""

    def associate_iocp(self, job: int, port: int, key: int) -> None:
        """Associate completion *port* with *job* under completion *key*."""

    def wait_iocp(self, port: int, timeout_ms: int) -> tuple[int, int] | None:
        """Dequeue ``(msg_id, key)`` from *port*, or ``None`` on ``WAIT_TIMEOUT``."""

    def post_iocp(self, port: int, msg_id: int, key: int) -> None:
        """Post a synthetic ``(msg_id, key)`` packet to *port*."""

    def peak_job_memory(self, job: int) -> int:
        """Read ``PeakJobMemoryUsed`` from *job*, in bytes."""

    def active_processes(self, job: int) -> int:
        """Read ``ActiveProcesses`` from *job*'s basic accounting info."""


class _KernelJobApi:
    """The job seam over kernel32; each failing call raises the error Windows reported.

    Library and last-error reader are arguments, so the whole sequence runs on any host against
    C function pointers built from ``_KERNEL32_SIGNATURES``; only binding them is Windows-only.
    """

    def __init__(self, k32: ctypes.CDLL, last_error: Callable[[], OSError]) -> None:
        """Wrap the loaded *k32*, reading the cause of each failure through *last_error*."""
        self._k32 = k32
        self._last_error = last_error

    def _check(self, result: object) -> None:
        """Raise the last error when a call returned its failure value, NULL or FALSE."""
        if not result:
            raise self._last_error()

    def create_job(self, memory_limit: int | None = None) -> int:
        """Create a job allowing explicit breakaway, with an optional *memory_limit*."""
        job = self._k32.CreateJobObjectW(None, None)
        self._check(job)
        limits = _JobExtendedLimits()
        flags = _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        if memory_limit is not None:
            flags |= _JOB_OBJECT_LIMIT_JOB_MEMORY
            limits.JobMemoryLimit = memory_limit
        limits.BasicLimitInformation.LimitFlags = flags
        info_class = _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION
        ref, size = ctypes.byref(limits), ctypes.sizeof(limits)
        if not self._k32.SetInformationJobObject(job, info_class, ref, size):
            # Read the cause before closing: closing is a kernel32 call that replaces it.
            error = self._last_error()
            self.close(job)
            raise error
        return int(job)

    def create_iocp(self) -> int:
        """Create a standalone IOCP (``FileHandle=INVALID_HANDLE_VALUE``)."""
        port = self._k32.CreateIoCompletionPort(_INVALID_HANDLE_VALUE, None, 0, 1)
        self._check(port)
        return int(port)

    def associate_iocp(self, job: int, port: int, key: int) -> None:
        """Bind *port* to *job* so kernel job notifications arrive under *key*."""
        assoc = _JobAssociateCompletionPort(CompletionKey=key, CompletionPort=port)
        self._check(
            self._k32.SetInformationJobObject(
                job,
                _JOB_OBJECT_ASSOCIATE_COMPLETION_PORT_INFORMATION,
                ctypes.byref(assoc),
                ctypes.sizeof(assoc),
            )
        )

    def wait_iocp(self, port: int, timeout_ms: int) -> tuple[int, int] | None:
        """Wait up to *timeout_ms* for one packet on *port*; ``None`` on ``WAIT_TIMEOUT``."""
        msg_id = ctypes.c_uint32()
        key = ctypes.c_size_t()
        overlapped = ctypes.c_void_p()
        ok = self._k32.GetQueuedCompletionStatus(
            port,
            ctypes.byref(msg_id),
            ctypes.byref(key),
            ctypes.byref(overlapped),
            timeout_ms,
        )
        if ok:
            return int(msg_id.value), int(key.value)
        error = self._last_error()
        if getattr(error, "winerror", None) == _WAIT_TIMEOUT:
            return None
        raise error

    def post_iocp(self, port: int, msg_id: int, key: int) -> None:
        """Post ``(msg_id, key)`` to *port* to wake a blocked waiter."""
        self._k32.PostQueuedCompletionStatus(port, msg_id, key, None)

    def peak_job_memory(self, job: int) -> int:
        """Read ``PeakJobMemoryUsed`` from *job*'s extended limit info, in bytes."""
        limits = _JobExtendedLimits()
        self._check(
            self._k32.QueryInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
                None,
            )
        )
        return int(limits.PeakJobMemoryUsed)

    def active_processes(self, job: int) -> int:
        """Read ``ActiveProcesses`` from *job*'s basic accounting info."""
        info = _JobBasicAccountingInfo()
        self._check(
            self._k32.QueryInformationJobObject(
                job,
                _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
                None,
            )
        )
        return int(info.ActiveProcesses)

    def assign(self, job: int, pid: int) -> None:
        """Put *pid* in *job* through a handle opened with exactly the rights assignment needs."""
        process = self._k32.OpenProcess(_ASSIGN_RIGHTS, False, pid)
        self._check(process)
        try:
            self._check(self._k32.AssignProcessToJobObject(job, process))
        finally:
            self._k32.CloseHandle(process)

    def resume(self, pid: int) -> None:
        """Resume *pid*'s threads; a process created suspended has exactly one."""
        thread_ids = self._thread_ids(pid)
        if not thread_ids:
            raise OSError(f"no thread found for the suspended child {pid}")
        for thread_id in thread_ids:
            thread = self._k32.OpenThread(_THREAD_SUSPEND_RESUME, False, thread_id)
            self._check(thread)
            try:
                if self._k32.ResumeThread(thread) == _RESUME_THREAD_FAILED:
                    raise self._last_error()
            finally:
                self._k32.CloseHandle(thread)

    def _thread_ids(self, pid: int) -> list[int]:
        """*pid*'s thread ids, from a system snapshot (Popen discards the thread handle)."""
        snapshot = self._k32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if snapshot == _INVALID_HANDLE_VALUE:
            raise self._last_error()
        try:
            entry = _ThreadEntry32(dwSize=ctypes.sizeof(_ThreadEntry32))
            thread_ids: list[int] = []
            more = self._k32.Thread32First(snapshot, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    thread_ids.append(entry.th32ThreadID)
                more = self._k32.Thread32Next(snapshot, ctypes.byref(entry))
            error = self._last_error()
            if getattr(error, "winerror", None) != _ERROR_NO_MORE_FILES:
                raise error
            return thread_ids
        finally:
            self._k32.CloseHandle(snapshot)

    def terminate(self, job: int) -> None:
        """Terminate every process in *job*, whoever its parent was and whether or not it lives."""
        self._check(self._k32.TerminateJobObject(job, _TERMINATED_EXIT_CODE))

    def close(self, job: int) -> None:
        """Close a handle (job or IOCP). Unchecked: runs in cleanup paths."""
        self._k32.CloseHandle(job)


def contain_with_memory(
    proc: subprocess.Popen[_Stream], api: _WinJobMemoryApi, memory_limit: int
) -> tuple[int, int]:
    """Create a memory-bounded job, associate its IOCP, assign *proc*, then resume it.

    Associating the IOCP before ``resume`` guarantees that even a 1 ms breach-and-exit posts
    ``JOB_OBJECT_MSG_JOB_MEMORY_LIMIT`` before the child can finish. Any failure kills the
    still-suspended child and closes whichever handles were opened before re-raising.
    """
    job: int | None = None
    port: int | None = None
    try:
        job = api.create_job(memory_limit=memory_limit)
        port = api.create_iocp()
        api.associate_iocp(job, port, proc.pid)
        api.assign(job, proc.pid)
        api.resume(proc.pid)
    except BaseException:
        proc.kill()
        if port is not None:
            api.close(port)
        if job is not None:
            api.close(job)
        raise
    return job, port


class WinJobMemoryWatchdog:
    """IOCP watcher for a Windows job bounded by ``JOB_OBJECT_LIMIT_JOB_MEMORY``.

    Matches ``MemoryWatchdog``'s surface so ``verdict``, ``drain_winjob``, and
    ``BoundedStream`` share the same breach, fail-closed, and reap-guard semantics.
    """

    def __init__(
        self,
        pid: int,
        limit: int,
        api: _WinJobMemoryApi,
        job: int,
        port: int,
        kill_tree_fn: _KillTreeFn,
        interval: float = boundedrun_memory.POLL_SECONDS,
        *,
        unreaped: Callable[[], bool] = lambda: True,
        observer: boundedrun_memory.TreeObserver | None = None,
    ) -> None:
        """Watch *job*'s IOCP *port* for *pid* under *limit*, updating *observer*."""
        if observer is not None:
            observer.pid = pid
        self._pid = pid
        self._limit = limit
        self._api = api
        self._job = job
        self._port = port
        self._kill_tree_fn = kill_tree_fn
        self._timeout_ms = max(1, int(interval * 1000))
        self._unreaped = unreaped
        self._observer = observer
        self._stopped = threading.Event()
        self._kill_lock = threading.Lock()
        self._started = False
        self._thread = threading.Thread(
            target=self._run, name="bounded_run winjob memory watchdog", daemon=True
        )
        self.breached = False
        self.peak = 0
        self.error: Exception | None = None
        self.kill_error: Exception | None = None

    def start(self) -> None:
        """Start draining the job's IOCP."""
        self._started = True
        self._thread.start()

    def stop(self) -> None:
        """Post the stop sentinel behind any queued kernel messages and wait, bounded."""
        acquired = self._kill_lock.acquire(timeout=boundedrun_memory.STOP_JOIN_SECONDS)
        first = not self._stopped.is_set()
        self._stopped.set()
        if acquired:
            self._kill_lock.release()
        if first:
            with contextlib.suppress(OSError):
                self._api.post_iocp(self._port, _STOP_MSG_ID, 0)
        if self._started:
            self._thread.join(timeout=boundedrun_memory.STOP_JOIN_SECONDS)

    @contextlib.contextmanager
    def kills_held(self) -> Iterator[None]:
        """Hold off breach kills while the body runs so a reap cannot race a kill."""
        with self._kill_lock:
            yield

    def _record_active(self) -> None:
        """Update *observer*'s ``max_processes`` from the job's ``ActiveProcesses``."""
        if self._observer is not None:
            active = self._api.active_processes(self._job)
            self._observer.max_processes = max(self._observer.max_processes, active)

    def _run(self) -> None:
        """Drain the IOCP until stopped or breached; record any error for the caller."""
        try:
            self._watch()
        except Exception as error:
            self.error = error
            if not self.breached:
                self._kill_after_failed_read()

    def _kill_after_failed_read(self) -> None:
        """Kill the tree when the IOCP watch itself fails; keep a kill error too."""
        try:
            self._kill_unless_stopped()
        except Exception as error:
            self.kill_error = error

    def _kill_unless_stopped(self) -> None:
        """Terminate the job tree unless the run ended or the child was already reaped."""
        with self._kill_lock:
            if self._stopped.is_set() or not self._unreaped():
                return
            self._kill_tree_fn(self._pid)

    def _watch(self) -> None:
        """Drain IOCP packets in FIFO order until a breach or the stop sentinel."""
        self._record_active()
        while True:
            event = self._api.wait_iocp(self._port, self._timeout_ms)
            if event is None:
                self._record_active()
                if self._stopped.is_set():
                    return
                continue
            msg_id, _key = event
            if msg_id == _STOP_MSG_ID:
                return
            self._record_active()
            if msg_id == _JOB_OBJECT_MSG_JOB_MEMORY_LIMIT:
                self.peak = max(self.peak, self._api.peak_job_memory(self._job))
                self.breached = True
                self._kill_unless_stopped()
                return


def drain_winjob(
    make_watchdog: Callable[[], WinJobMemoryWatchdog],
    argv: Sequence[str],
    limit: int,
    drain: Callable[[], tuple[_Stream, _Stream]],
    abandon: Callable[[], None],
) -> tuple[_Stream, _Stream]:
    """Run *drain* under a :class:`WinJobMemoryWatchdog`; raise on breach or watch error."""
    try:
        watchdog = make_watchdog()
        watchdog.start()
    except Exception:
        abandon()
        raise
    try:
        stdout, stderr = drain()
    except (subprocess.TimeoutExpired, OutputLimitExceeded) as expired:
        watchdog.stop()
        outcome = boundedrun_memory.verdict(
            watchdog, argv, limit, expired.output, expired.stderr
        )
        if outcome is None:
            raise
        raise outcome from watchdog.error
    finally:
        watchdog.stop()
    outcome = boundedrun_memory.verdict(watchdog, argv, limit, stdout, stderr)
    if outcome is not None:
        raise outcome from watchdog.error
    return stdout, stderr

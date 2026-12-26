"""Bound a captured subprocess so a surviving grandchild cannot outlive the timeout.

Why this exists
---------------
``subprocess.run(..., capture_output=True, timeout=N)`` looks like a bound on the whole call.
It is not. On ``TimeoutExpired`` CPython on Windows kills only the direct child, then goes back
to reading the captured pipes to assemble the exception's ``output``, and any surviving
*grandchild* that inherited those handles keeps them open, so that read blocks indefinitely. On
POSIX the same call returns near the bound but leaves the grandchild running. The bound is
reliable for a leaf child and unreliable for exactly the nested case the bound exists to catch,
which is the shape an orchestrator has.

This module inverts the order: on expiry it kills the whole process tree first, and only then
touches the streams. Measured on Windows: the unfixed path did not return within 5 minutes
against a 3.0s bound; this path, then killing through ``taskkill /T``, returned in 3.97s.

On Windows the tree is a job object the child joins while still suspended. A nested run's job
nests inside it, so the kill reaches every descendant whether or not the child is alive. On
POSIX the child leads a process group, but a descendant that itself runs ``run_bounded`` leads a
new session, beyond that group's reach, so the kill freezes every group reachable from the
child's through the process table, then kills them all (``src/boundedrun_posix_tree.py``). Only
a descendant whose own parent exited before the kill, and which left that parent's group, is
out of the POSIX walk's reach. ``bounded_run.md`` records why, and what has been run where.

``memory_limit=`` bounds the tree's memory too: on macOS and Linux a watchdog thread sums the
tree's footprint every ``boundedrun_memory.POLL_SECONDS`` and, past the limit, kills the tree
and raises ``MemoryLimitExceeded`` (or ``MemoryWatchFailed``, killing it too, should a read
fail). On Windows, the child's job object enforces ``JOB_OBJECT_LIMIT_JOB_MEMORY`` in the
kernel and posts breaches to an I/O Completion Port associated before the child is resumed
(``src/boundedrun_winjob.py``).

Entry point assumptions
-----------------------
``run_bounded`` is a drop-in for a capturing ``subprocess.run``: it bakes in ``capture_output``,
``encoding``/``errors`` (the policy ``stdio_utf8`` defines), and ``check=False``, returns a
``CompletedProcess``, and raises ``subprocess.TimeoutExpired`` carrying partial output. Every
existing ``except subprocess.TimeoutExpired`` handler therefore keeps working unchanged.
``stream_bounded`` alone does not capture: it hands the caller stdout to read as it comes.

This module is a library: it has no CLI, and each tool imports it after putting this folder on
``sys.path`` from its own location, as ``bounded_run.md`` documents.
"""

from __future__ import annotations

import contextlib
import ctypes
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

# stdio_utf8 is the shared stream-policy library, resolved from this file's own location so the
# module does not depend on where the tree lives or on the working directory.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "stdio_utf8"))

import stdio_utf8

# Private implementation helpers live in this tool's src/ folder.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from boundedrun_capture import OutputLimitExceeded as OutputLimitExceeded
import boundedrun_contained
from boundedrun_cpu import CpuObserver as CpuObserver
from boundedrun_drain import (
    KILL_GRACE_SECONDS as KILL_GRACE_SECONDS,
    Clock,
    KillTreeFn,
    _communicate_bounded as _communicate_bounded,
    _Stream,
    refuse_bad_call,
    sleep_inclusive_clock as sleep_inclusive_clock,
)

# The Win32 structure layouts and kernel32 function table, re-exported under their old names.
from boundedrun_kernel32 import (
    _KERNEL32_SIGNATURES as _KERNEL32_SIGNATURES,
    _JobExtendedLimits as _JobExtendedLimits,
    _ThreadEntry32 as _ThreadEntry32,
    taskkill_bin,
)
import boundedrun_live
from boundedrun_live import live_pids as live_pids  # public: is a child now reachable?
import boundedrun_memory
from boundedrun_memory import MemoryLimitExceeded as MemoryLimitExceeded
from boundedrun_memory import MemoryWatchFailed as MemoryWatchFailed
from boundedrun_memory import TreeObserver as TreeObserver
import boundedrun_posix_tree
import boundedrun_spawn
from boundedrun_spawn_flags import spawn_creationflags
import boundedrun_stream
from boundedrun_stream import BoundedStream as BoundedStream
import boundedrun_winjob
from boundedrun_winjob import (
    _INVALID_HANDLE_VALUE as _INVALID_HANDLE_VALUE,
    _JobApi as _JobApi,
    _KernelJobApi as _KernelJobApi,
    _WinJobMemoryApi,
)

#: Bound on the tree-kill call itself. A kill that cannot complete must not become the new hang.
KILL_TIMEOUT_SECONDS = 10.0

#: The job API this platform contains children with, or None where the process group already is
#: the tree. A module attribute rather than a constant, so tests can route spawns through a fake.
_job_api_factory: Callable[[], _WinJobMemoryApi] | None

# An if, not a function-level assert: mypy did not narrow on `assert sys.platform == "win32"`
# there (measured), and WinDLL, WinError, and get_last_error are declared for win32 alone.
if sys.platform == "win32":

    def _bind_kernel32() -> ctypes.CDLL:  # pragma: only-on win32
        """Load kernel32 with every ``_KERNEL32_SIGNATURES`` entry applied to its function."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, restype, argtypes in _KERNEL32_SIGNATURES:
            function = getattr(kernel32, name)
            function.restype = restype
            function.argtypes = argtypes
        return kernel32

    def _last_windows_error() -> OSError:  # pragma: only-on win32
        """The calling thread's last kernel32 error, as the ``OSError`` subclass it maps to."""
        return ctypes.WinError(ctypes.get_last_error())

    def _win32_job_api() -> _WinJobMemoryApi:  # pragma: only-on win32
        """The real job API, bound per spawn: reloading a loaded DLL only takes a reference."""
        return _KernelJobApi(_bind_kernel32(), _last_windows_error)

    _job_api_factory = _win32_job_api  # pragma: only-on win32
else:  # pragma: only-on posix
    _job_api_factory = None

#: Each running child's job, by pid, until its run ends: how kill_tree(pid) reaches a tree whose
#: leader already exited. The pid cannot be reused meanwhile; the child's Popen holds its handle.
_JOBS: dict[int, tuple[_JobApi, int]] = {}

#: Each memory-bounded Windows child's IOCP handle, by pid, closed in ``_release`` after stop.
_JOB_PORTS: dict[int, tuple[_WinJobMemoryApi, int]] = {}


def kill_tree(pid: int) -> None:
    """Kill process *pid* and every descendant it spawned.

    A child this module started, while its run lasts, is killed through its job, which reaches
    every descendant whether or not *pid* is still alive. Any other pid gets the platform's tree
    kill: ``taskkill /T`` on Windows, which reaches only descendants still linked to a live *pid*,
    or on POSIX a freeze of every group reachable from *pid*'s, then a kill of each
    (``boundedrun_posix_tree.freeze_and_kill``), where *pid* must lead its own process group.
    A *pid* below 2 raises ValueError on every platform, before anything is signaled.
    """
    boundedrun_posix_tree.refuse_unsignalable_root(pid)
    registered = _JOBS.get(pid)
    if registered is not None:
        api, job = registered
        # A member that may not be terminated keeps running, as with the POSIX arm's EPERM: the
        # bounded re-read then expires without output, rather than the kill raising in its place.
        with contextlib.suppress(PermissionError):
            api.terminate(job)
        return
    if sys.platform == "win32":
        subprocess.run(  # reliability: ignore[RL005] leaf; pragma: only-on win32
            [taskkill_bin(), "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            timeout=KILL_TIMEOUT_SECONDS,
            check=False,
        )
    else:  # pragma: only-on posix
        boundedrun_posix_tree.kill_tree_posix(pid, KILL_TIMEOUT_SECONDS)


def kill_live_trees() -> int:
    """Kill every running child's tree, for a caller's signal handler; the count killed."""
    return boundedrun_live.kill_each(kill_tree)


def _contain(proc: subprocess.Popen[_Stream], api: _JobApi) -> int:
    """Put the still-suspended *proc* in a new job, then let it run; return the job.

    Resuming first would let it start a grandchild outside the job. Any failure kills the child
    before re-raising: left suspended, it would sit out the timeout and be reported as a hang.
    """
    job: int | None = None
    try:
        job = api.create_job()
        api.assign(job, proc.pid)
        api.resume(proc.pid)
    except BaseException:
        proc.kill()
        if job is not None:
            api.close(job)
        raise
    return job


def _start_contained(
    proc: subprocess.Popen[_Stream], memory_limit: int | None = None
) -> None:
    """Register a job (and IOCP when *memory_limit* is set) for *proc* on Windows."""
    if _job_api_factory is None:
        return
    api = _job_api_factory()
    if memory_limit is None:
        _JOBS[proc.pid] = (api, _contain(proc, api))
        return
    job, port = boundedrun_winjob.contain_with_memory(proc, api, memory_limit)
    _JOBS[proc.pid] = (api, job)
    _JOB_PORTS[proc.pid] = (api, port)


def _release(pid: int) -> None:
    """Forget *pid*'s job and IOCP port and close their handles, if any."""
    port_entry = _JOB_PORTS.pop(pid, None)
    if port_entry is not None:
        port_api, port = port_entry
        port_api.close(port)
    registered = _JOBS.pop(pid, None)
    if registered is not None:
        api, job = registered
        api.close(job)


def _make_win_watchdog(
    proc: subprocess.Popen[_Stream],
    memory: boundedrun_memory.MemoryBound,
    kill_tree_fn: KillTreeFn,
) -> boundedrun_winjob.WinJobMemoryWatchdog:  # pragma: only-on win32
    """Build the IOCP watcher for *proc*'s already-contained Windows job."""
    _job_api, job = _JOBS[proc.pid]
    api, port = _JOB_PORTS[proc.pid]
    return boundedrun_winjob.WinJobMemoryWatchdog(
        proc.pid,
        memory.limit,
        api,
        job,
        port,
        kill_tree_fn,
        unreaped=lambda: proc.returncode is None,
        observer=memory.observer,
    )


def _win_watchdog_factory(
    memory: boundedrun_memory.MemoryBound | None,
    kill_tree_fn: KillTreeFn,
) -> (
    Callable[[subprocess.Popen[_Stream]], boundedrun_winjob.WinJobMemoryWatchdog] | None
):
    """Factory for the Windows IOCP watcher when *memory* is a win32 bound, else None."""
    if memory is not None and memory.reader is None:  # pragma: only-on win32
        bound = memory
        return lambda child: _make_win_watchdog(child, bound, kill_tree_fn)
    return None


def _drainer(
    argv: Sequence[str],
    timeout: float,
    kill_tree_fn: KillTreeFn,
    stdin_data: _Stream | None,
    clock: Clock | None = None,
    memory: boundedrun_memory.MemoryBound | None = None,
    cpu: CpuObserver | None = None,
) -> Callable[[subprocess.Popen[_Stream]], tuple[_Stream, _Stream]]:
    """The drain the spawn runs on a registered child (property 8), bound to its bounds."""
    contain: Callable[[subprocess.Popen[_Stream]], None] = (
        _start_contained
        if memory is None
        else lambda child: _start_contained(child, memory.limit)
    )
    win_watchdog: (
        Callable[[subprocess.Popen[_Stream]], boundedrun_winjob.WinJobMemoryWatchdog]
        | None
    ) = _win_watchdog_factory(memory, kill_tree_fn)
    return lambda child: boundedrun_contained.drain_contained(
        child, argv, timeout, kill_tree_fn, stdin_data, clock, memory,
        contain=contain, release=_release, cpu=cpu, win_watchdog=win_watchdog,
    )  # fmt: skip


def run_bounded(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    stdin_text: str | None = None,
    kill_tree_fn: KillTreeFn = kill_tree,
    clock: Clock | None = None,
    hide_window: bool = False,
    inherit_stderr: bool = False,
    memory_limit: int | None = None,
    tree_observer: TreeObserver | None = None,
    cpu_observer: CpuObserver | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run *argv*, capturing text output, bounded by *timeout* with a real tree kill.

    *stdin_text* feeds the child on stdin; a pipe is opened only when it is given, and a caller
    that passes nothing gets ``DEVNULL``, an immediate EOF. Text rather than bytes, for a
    caller whose input is text; see :func:`run_bounded_bytes` for the binary case. A ``str``
    or ``bytes`` *argv* is a TypeError.

    *clock*, when given, measures *timeout* on it instead of ``time.monotonic()``, which stops
    while a Mac sleeps: pass :func:`sleep_inclusive_clock` for a bound in wall time. It raises
    ValueError with non-empty *stdin_text*, before spawning.

    *hide_window* starts the child with no console window on Windows, and is ignored elsewhere.

    *inherit_stderr* gives the child this process's own stderr instead of a pipe, so whatever
    it writes there reaches the operator as it is written, and the result's ``stderr`` is
    ``""``; past *timeout*, the raised ``TimeoutExpired``'s ``stderr`` is ``None``.

    *memory_limit*, in bytes, bounds the memory of the child's whole process tree. On macOS
    and Linux a watchdog polls the tree; on Windows the child's job object enforces
    ``JOB_OBJECT_LIMIT_JOB_MEMORY`` in the kernel and reports breaches over an I/O Completion
    Port. Past the limit, the tree is killed and :class:`MemoryLimitExceeded` is raised with
    the partial output; if watching fails, the tree is killed and :class:`MemoryWatchFailed`
    is raised. Unknown platforms and any value that is not a positive ``int`` raise ValueError
    before spawning. *tree_observer*, which needs *memory_limit*, records the max active
    processes observed and the child's pid (:class:`TreeObserver`), and *cpu_observer* records
    the child's CPU and peak memory at its reap (:class:`CpuObserver`).

    Deliberately not used as a context manager: ``Popen.__exit__`` calls an unbounded ``wait()``,
    which would reintroduce the very hang this module removes on the failed-kill path.
    """
    refuse_bad_call(argv, timeout, clock, stdin_text)
    memory = boundedrun_memory.memory_bound(memory_limit, sys.platform, tree_observer)
    flags = spawn_creationflags(platform=sys.platform, hide_window=hide_window)
    proc, (stdout, stderr) = boundedrun_spawn.run_text(
        argv,
        cwd=cwd,
        env=env,
        piped_stdin=stdin_text is not None,
        creationflags=flags,
        encoding=stdio_utf8.ENCODING,
        errors=stdio_utf8.CAPTURE_ERRORS,
        drain=_drainer(
            argv, timeout, kill_tree_fn, stdin_text, clock, memory, cpu_observer
        ),
        kill_tree_fn=kill_tree_fn,
        inherit_stderr=inherit_stderr,
    )
    # An inherited stderr was never read here: the drain returned None for it.
    captured = "" if inherit_stderr else stderr
    return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, captured)


def run_bounded_bytes(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    stdin_bytes: bytes | None = None,
    kill_tree_fn: KillTreeFn = kill_tree,
    clock: Clock | None = None,
    hide_window: bool = False,
    memory_limit: int | None = None,
    tree_observer: TreeObserver | None = None,
    cpu_observer: CpuObserver | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Binary-mode sibling of :func:`run_bounded`, for a caller that feeds and reads raw bytes.

    Exists for a caller that runs a program such as git in binary mode with piped stdin. Kept a
    separate named function rather than a ``text: bool`` switch so each has one reason to exist
    and mypy needs no ``@overload``. Its no-stdin arm is ``DEVNULL``, and *clock*,
    *hide_window*, *memory_limit*, *tree_observer*, and *cpu_observer* mean what they do on
    :func:`run_bounded`.
    """
    refuse_bad_call(argv, timeout, clock, stdin_bytes)
    memory = boundedrun_memory.memory_bound(memory_limit, sys.platform, tree_observer)
    flags = spawn_creationflags(platform=sys.platform, hide_window=hide_window)
    proc, (stdout, stderr) = boundedrun_spawn.run_bytes(
        argv,
        cwd=cwd,
        env=env,
        piped_stdin=stdin_bytes is not None,
        creationflags=flags,
        drain=_drainer(
            argv, timeout, kill_tree_fn, stdin_bytes, clock, memory, cpu_observer
        ),
        kill_tree_fn=kill_tree_fn,
    )
    return subprocess.CompletedProcess(list(argv), proc.returncode, stdout, stderr)


def stream_bounded(
    argv: Sequence[str],
    *,
    timeout: float,
    cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    kill_tree_fn: KillTreeFn = kill_tree,
    hide_window: bool = False,
    memory_limit: int | None = None,
    tree_observer: TreeObserver | None = None,
) -> BoundedStream:
    """A :class:`BoundedStream` over *argv*'s stdout, as bytes, for a ``with`` statement.

    The caller reads the output as it comes, for a child whose output is too large to hold,
    while the tree stays under *timeout* (on ``time.monotonic()``) and *memory_limit*, killed by
    *kill_tree_fn*, as in :func:`run_bounded`; leaving the ``with`` early or by raising kills
    it (``src/boundedrun_stream.py``). Every refusal is raised here, before anything is
    spawned, and nothing starts until the stream is entered.
    """
    refuse_bad_call(argv, timeout, None, None)
    memory = boundedrun_memory.memory_bound(memory_limit, sys.platform, tree_observer)
    flags = spawn_creationflags(platform=sys.platform, hide_window=hide_window)
    contain: Callable[[subprocess.Popen[bytes]], None] = (
        _start_contained
        if memory is None
        else lambda child: _start_contained(child, memory.limit)
    )
    win_watchdog: (
        Callable[[subprocess.Popen[bytes]], boundedrun_winjob.WinJobMemoryWatchdog]
        | None
    ) = _win_watchdog_factory(memory, kill_tree_fn)
    spawn = boundedrun_stream.StreamSpawn(
        cwd, env, flags, contain, _release, win_watchdog
    )
    return BoundedStream(argv, timeout, kill_tree_fn, memory, spawn)

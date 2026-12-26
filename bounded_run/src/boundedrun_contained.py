"""Drain a registered ``bounded_run`` child: contain it, wait under its bounds, release it.

Private to ``bounded_run``: it sits in that tool's own ``src/`` folder, so nothing outside the
tool folder imports it. Its name carries the tool's prefix, so it cannot shadow another tool's
module on ``sys.path``.

Why it sits apart
-----------------
The spawn lives in ``boundedrun_spawn`` and the streaming entry point's own ``Popen`` in
``boundedrun_stream``; this module is only the order a capturing run's drain follows:
containment first, then the timed wait (``boundedrun_drain``), under the memory watchdog when
a limit is set (``boundedrun_memory``), and the release however it ends. The containment
itself and the release are wired from ``bounded_run.py`` (backed by ``src/boundedrun_winjob.py``
for Windows job objects) and arrive here as arguments.

Entry point assumptions
-----------------------
Imported by ``bounded_run`` alone, with this ``src/`` already on ``sys.path``. Standard library
and this ``src/``'s siblings only.
"""

from __future__ import annotations

import contextlib
import subprocess
from collections.abc import Callable, Sequence
from typing import cast

import boundedrun_capture
import boundedrun_cpu
import boundedrun_memory
import boundedrun_winjob
from boundedrun_drain import (
    KILL_GRACE_SECONDS,
    Clock,
    KillTreeFn,
    _communicate_bounded,
    _kill_and_reap,
    _Stream,
)


def _cleanup_uncontained(proc: subprocess.Popen[_Stream]) -> None:
    """Close any open pipe streams on *proc* and reap it within ``KILL_GRACE_SECONDS``."""
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=KILL_GRACE_SECONDS)


def drain_contained(
    proc: subprocess.Popen[_Stream],
    argv: Sequence[str],
    timeout: float,
    kill_tree_fn: KillTreeFn,
    stdin_data: _Stream | None,
    clock: Clock | None,
    memory: boundedrun_memory.MemoryBound | None,
    *,
    contain: Callable[[subprocess.Popen[_Stream]], None],
    release: Callable[[int], None],
    cpu: boundedrun_cpu.CpuObserver | None = None,
    win_watchdog: Callable[
        [subprocess.Popen[_Stream]], boundedrun_winjob.WinJobMemoryWatchdog
    ]
    | None = None,
) -> tuple[_Stream, _Stream]:
    """*contain* the registered *proc*, drain it under the bound, and *release* it after.

    With a *memory* bound the drain runs under its watchdog, which starts only now, once the
    child is registered and contained, and stops when the drain ends. A *cpu* observer is
    hooked onto the reap first, so whichever ending reaps the child records what it used
    (``boundedrun_cpu``). A confined command's output is held only up to a limit
    (``boundedrun_capture``).
    """
    boundedrun_cpu.observe_reap(proc, cpu)

    limit = boundedrun_capture.output_limit(argv)
    # It answers `communicate` as the Popen does, which is all the wait asks of it.
    child = (
        proc
        if limit is None
        else cast(
            "subprocess.Popen[_Stream]",
            boundedrun_capture.CappedChild(proc, argv, limit, kill_tree_fn),
        )
    )

    def drain() -> tuple[_Stream, _Stream]:
        """The time-bounded drain, the whole of it when no memory bound is set."""
        return _communicate_bounded(
            child, argv, timeout, kill_tree_fn, stdin_data, clock
        )

    try:
        try:
            contain(proc)
        except OSError:
            _cleanup_uncontained(proc)
            raise
        if memory is not None:
            abandon = lambda: _kill_and_reap(child, kill_tree_fn)  # noqa: E731
            if memory.reader is not None:  # pragma: only-on posix
                return boundedrun_memory.drain_watched(
                    proc.pid,
                    argv,
                    memory.limit,
                    memory.reader,
                    kill_tree_fn,
                    drain,
                    abandon,
                    unreaped=lambda: proc.returncode is None,
                    observer=memory.observer,
                )
            else:  # pragma: only-on win32
                assert (
                    win_watchdog is not None
                )  # win32 memory_bound pairs with win_watchdog
                return boundedrun_winjob.drain_winjob(
                    lambda: win_watchdog(proc),
                    argv,
                    memory.limit,
                    drain,
                    abandon,
                )
        return drain()
    finally:
        release(proc.pid)

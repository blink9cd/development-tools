"""Read a ``bounded_run`` child's CPU seconds and peak memory from its reap: ``CpuObserver``.

Private to ``bounded_run``: it sits in that tool's own ``src/`` folder, so nothing outside the
tool folder imports it. Its name carries the tool's prefix, so it cannot shadow another tool's
module on ``sys.path``. ``bounded_run`` re-exports :class:`CpuObserver`.

Why the reap, and why this seam
-------------------------------
The kernel hands a child's CPU time (user + sys) and peak resident memory to its parent at the
reap, through ``wait4``'s rusage, and nowhere else once the child is gone. ``Popen`` reaps with
``os.waitpid``, which throws the rusage away, and it reaps inside ``communicate``, so no caller
can reap first. Every ``Popen`` reap on POSIX (``wait``, and so ``communicate``) goes through
its one method ``_try_wait``; :func:`observe_reap` shadows it on the one instance with a
``wait4`` that keeps the rusage and returns exactly what ``waitpid`` would have. ``poll`` reaps
by its own ``waitpid`` instead, but no capturing run's ending calls it.

``_try_wait`` is private to CPython, present from 3.3 through 3.14 (read in their sources); a
CPython without it leaves every observer unread rather than failing the run, and
``tests/test_cpu_observer.py`` fails first on such an interpreter. The process-wide
alternative, a ``RUSAGE_CHILDREN`` delta around the run, was rejected: any other child this
process reaps meanwhile (the POSIX tree kill runs one) would be counted as this one's, and its
peak memory is a high-water mark over every child ever reaped, so a small child after a large
one could not be read at all.

Entry point assumptions
-----------------------
Imported by ``bounded_run`` and ``boundedrun_contained``, with this ``src/`` already on
``sys.path``. Standard library only.
"""

from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

#: The name of ``Popen``'s one POSIX reap method, the seam this module shadows per instance.
_REAP_METHOD = "_try_wait"

#: Bytes in one unit of ``ru_maxrss`` off macOS, where the kernel counts it in kilobytes. macOS
#: counts it in bytes (measured there: a child that touched 512 MiB read 538329088).
LINUX_MAXRSS_UNIT = 1024

#: ``os.wait4``'s shape: (pid, options) -> (pid, wait status, rusage).
_Wait4 = Callable[[int, int], "tuple[int, int, Any]"]


@dataclasses.dataclass
class CpuObserver:
    """What a run's direct child used, CPU and memory, filled in once the run reaps it.

    ``seconds`` is ``ru_utime + ru_stime`` from ``wait4``'s rusage for the child. That rusage
    folds in every descendant the child itself waited for (measured on macOS; BSD and Linux
    define it so), so a wrapper that runs and waits for the real program reports the program's CPU too.
    A descendant still running, or left unreaped, when the child exits is not counted.

    ``max_rss_bytes`` is the same rusage's ``ru_maxrss``, in bytes on every platform: the
    largest resident memory of any one process among the child and the descendants it waited
    for, never their sum. It is resident memory, so pages the system compressed or swapped out
    before the peak are not in it.

    Both are ``None`` while the child is unreaped, and for good where they cannot be read: a run
    refused before spawning, a child some other code reaped, a kill whose reap expired, Windows
    (no ``wait4``), or a CPython without the reap seam (see the module docstring).
    """

    seconds: float | None = None
    max_rss_bytes: int | None = None


def observe_reap(proc: subprocess.Popen[Any], observer: CpuObserver | None) -> None:
    """Make *proc*'s reap record what it used in *observer*; nothing when it is ``None``.

    Installs no hook where ``os.wait4`` or the reap seam is missing, so ``observer.seconds`` stays
    ``None`` there and the run is unchanged.
    """
    if observer is None:
        return
    wait4: _Wait4 | None = getattr(os, "wait4", None)
    if wait4 is None or not callable(getattr(proc, _REAP_METHOD, None)):
        return
    setattr(proc, _REAP_METHOD, _reaping_with_rusage(proc.pid, wait4, observer))


def _reaping_with_rusage(
    pid: int,
    wait4: _Wait4,
    observer: CpuObserver,
    *,
    platform: str = sys.platform,
) -> Callable[[int], tuple[int, int]]:
    """A ``_try_wait`` for *pid* that reaps through *wait4* and records the rusage.

    It returns what ``waitpid`` would have, so ``Popen`` sets ``returncode`` as it always does.
    A child already reaped elsewhere (``ChildProcessError``) answers ``(pid, 0)``, exactly what
    CPython's own ``_try_wait`` answers then (3.3 through 3.14), and *observer* stays unread.
    It holds the pid, never the ``Popen`` or one of its bound methods: stored on that
    ``Popen``, either would make a reference cycle, freed only by the cycle collector.
    *platform*, a ``sys.platform`` value, decides the unit ``ru_maxrss`` is read in.
    """
    unit = 1 if platform == "darwin" else LINUX_MAXRSS_UNIT

    def try_wait(wait_flags: int) -> tuple[int, int]:
        """Reap *pid* under *wait_flags*, keeping what it used once it is reaped."""
        try:
            reaped, status, usage = wait4(pid, wait_flags)
        except ChildProcessError:
            return pid, 0
        if reaped == pid:
            observer.seconds = usage.ru_utime + usage.ru_stime
            observer.max_rss_bytes = usage.ru_maxrss * unit
        return reaped, status

    return try_wait

"""Bound a ``bounded_run`` child's memory: POSIX polling watchdog and shared bound types.

Private to ``bounded_run``: it sits in that tool's own ``src/`` folder, so nothing outside the
tool folder imports it. Its name carries the tool's prefix, so it cannot shadow another tool's
module on ``sys.path``.

Why a watchdog on POSIX, and a job limit on Windows
---------------------------------------------------
macOS refuses any lowered ``RLIMIT_DATA`` or ``RLIMIT_AS`` with ``EINVAL``, and Linux
``RLIMIT_AS`` lets a child handle ``NULL`` from ``malloc`` by exiting non-zero like an input
rejection. So macOS and Linux run a parent-side watchdog polling the tree every
:data:`POLL_SECONDS`, killing the tree on a breach (:class:`MemoryLimitExceeded`) or on any
read failure (:class:`MemoryWatchFailed`, fail closed). Windows enforces
``JOB_OBJECT_LIMIT_JOB_MEMORY`` in the kernel via ``boundedrun_winjob``.

The walk and POSIX footprint readers live in ``boundedrun_memread``.

Entry point assumptions
-----------------------
Imported by ``bounded_run``, ``boundedrun_contained``, ``boundedrun_stream``, and
``boundedrun_winjob``, with this ``src/`` already on ``sys.path``. Standard library only.
"""

from __future__ import annotations

import contextlib
import mmap
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import NamedTuple, Optional, Protocol, TypeVar, Union

from boundedrun_capture import OutputLimitExceeded
from boundedrun_memread import (
    LibprocReader,
    ProcfsReader,
    TreeReader,
    TreeWalkOverCap,
    TreeWalkOverTime,
    bind_libproc,
    tree_usage,
)
from boundedrun_rootwatch import check_root

#: Seconds between two reads of the tree's footprint. The overshoot past the limit is about
#: the child's allocation rate times this; a shorter poll costs one tree walk per interval.
POLL_SECONDS = 0.02

#: Bound on each of stop's two waits, for a kill under way and for the thread: longer than a
#: whole tree kill (``bounded_run.KILL_TIMEOUT_SECONDS`` plus an overdue snapshot's reap
#: grace), which a test asserts rather than this restating, so stopping never cuts a kill
#: short and never hangs the run.
STOP_JOIN_SECONDS = 15.0

#: The most characters of a read error's text a failed watch's message carries.
_READ_ERROR_CHARS = 200

#: Where Linux mounts the process table.
_PROC_ROOT = Path("/proc")

#: The streams' type: str from ``run_bounded``, bytes from ``run_bounded_bytes``.
_Stream = TypeVar("_Stream", str, bytes)

#: A tree kill: pid -> None, the same seam the timeout path uses.
_KillTreeFn = Callable[[int], None]

#: Captured output as the two entry points give it.
_Output = Optional[Union[str, bytes]]


class MemoryLimitExceeded(subprocess.SubprocessError):
    """The child's process tree used more than *limit* bytes, and was killed for it.

    Carries the argv as *cmd*, the *limit*, the largest total the watchdog observed as *peak*
    (past the limit by up to one poll's allocation), and whatever output the run captured
    before the kill, as ``output``/``stdout`` and ``stderr``, the way ``TimeoutExpired`` does.
    """

    def __init__(
        self,
        cmd: Sequence[str],
        limit: int,
        peak: int,
        output: _Output = None,
        stderr: _Output = None,
    ) -> None:
        """Record the run that breached and what it left behind."""
        super().__init__(cmd, limit, peak)
        self.cmd = list(cmd)
        self.limit = limit
        self.peak = peak
        self.output = output
        self.stderr = stderr

    def __str__(self) -> str:
        """Name the command, the limit and the peak, in bytes."""
        return (
            f"Command '{self.cmd}' exceeded its memory limit of {self.limit} bytes "
            f"(peak {self.peak} bytes observed) and was killed"
        )

    @property
    def stdout(self) -> _Output:
        """The captured stdout: an alias for ``output``, as on ``TimeoutExpired``."""
        return self.output


def _printable(text: str) -> str:
    """*text* with each unprintable character (ESC, a bidi mark, a lone surrogate) escaped."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


def _describe_read_error(error: Exception | None) -> str:
    """``": <type>: <text>"`` for a message, one bounded line; ``""`` for no error.

    An OSError gives its ``strerror`` alone, never its filename, and a text that still holds a
    path separator is left out, so no path reaches a log through the message. What is not
    printable is escaped, so the text cannot steer a terminal or fail to encode.
    """
    if error is None:
        return ""
    name = type(error).__name__
    known = error.strerror if isinstance(error, OSError) else None
    text = " ".join((known or str(error)).split())
    if not text or "/" in text or "\\" in text:
        return f": {name}"
    # Cut before escaping, so a huge text is never walked, and after, since escapes are longer.
    return f": {name}: {_printable(text[:_READ_ERROR_CHARS])[:_READ_ERROR_CHARS]}"


class MemoryWatchFailed(subprocess.SubprocessError):
    """The watchdog could not read the child's tree, so it killed the tree rather than run blind.

    A sibling of :class:`MemoryLimitExceeded`, not a kind of it: no breach was observed. Its
    ``__cause__`` is the read error, also kept as *read_error* so the message names it before
    any raise. Carries the argv as *cmd*, the *limit* that could not be
    held, the output captured before the kill as ``output``/``stdout`` and ``stderr``, and
    *kill_error*: the kill's own error when that kill raised too, else None.
    """

    def __init__(
        self,
        cmd: Sequence[str],
        limit: int,
        output: _Output = None,
        stderr: _Output = None,
        kill_error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        """Record the run whose watch failed and what it left behind."""
        super().__init__(cmd, limit)
        self.cmd = list(cmd)
        self.limit = limit
        self.output = output
        self.stderr = stderr
        self.kill_error = kill_error
        self.read_error = read_error

    @property
    def walk_over_time(self) -> bool:
        """Whether the read failed only by passing the walk's own time limit.

        A loaded host can cause that, and so can a child forking faster than the walk reads.
        """
        return isinstance(self.read_error, TreeWalkOverTime)

    @property
    def walk_over_count(self) -> bool:
        """Whether the read failed on the walk's process-count cap: the child's own doing."""
        error = self.read_error
        return isinstance(error, TreeWalkOverCap) and not self.walk_over_time

    def __str__(self) -> str:
        """Name the command, the limit that could not be held, and the read error."""
        return (
            f"Command '{self.cmd}' was killed: its memory limit of {self.limit} bytes "
            "could not be watched (the tree's footprint could not be read"
            f"{_describe_read_error(self.read_error)})"
        )

    @property
    def stdout(self) -> _Output:
        """The captured stdout: an alias for ``output``, as on ``TimeoutExpired``."""
        return self.output


class TreeObserver:
    """What a watched run's watchdog saw of the child's tree, filled in as it polls.

    Pass one as ``tree_observer=`` beside ``memory_limit=``; after the run, returned or raised,
    ``max_processes`` is the most processes one poll found in the tree, the child included:
    0 before any poll, 1 for a child that ran alone, more once any descendant was seen. A
    descendant that started and ended between two polls is never seen.

    ``pid`` is the direct child's process ID, set as its watchdog is made, before the first
    poll, so a caller that must name the child afterward (a crash-report claim) can, however
    the run ended: ``None`` only when no child was watched (it never started, the run was
    refused before spawning, or the child started but containing it, in its Windows job,
    raised before its watchdog was made). Once the run has ended that pid is free for
    the system to reuse, so it names the child only together with the time it ran.
    """

    def __init__(self) -> None:
        """Start having seen nothing."""
        self.max_processes = 0
        self.pid: int | None = None


class Watchdog(Protocol):
    """Shared surface of the POSIX poller and the Windows job-object IOCP watcher."""

    breached: bool
    peak: int
    error: Exception | None
    kill_error: Exception | None
    _thread: threading.Thread

    def start(self) -> None:
        """Start watching."""

    def stop(self) -> None:
        """Stop watching and wait, bounded, for the watcher thread."""

    def kills_held(self) -> contextlib.AbstractContextManager[None]:
        """Hold off breach kills while the body runs."""


class MemoryBound(NamedTuple):
    """A validated limit, the reader that measures it (None on win32), and any observer."""

    limit: int
    reader: TreeReader | None
    observer: TreeObserver | None = None


def _libproc_reader() -> TreeReader:
    """The macOS reader over the real ``libproc``."""
    return LibprocReader(bind_libproc())


def _procfs_reader() -> TreeReader:
    """The Linux reader over the real ``/proc``."""
    return ProcfsReader(_PROC_ROOT, mmap.PAGESIZE)


#: The reader each POSIX ``sys.platform`` value is watched with; Windows uses job objects.
_READERS: dict[str, Callable[[], TreeReader]] = {
    "darwin": _libproc_reader,
    "linux": _procfs_reader,
}


def memory_bound(
    limit: object, platform: str, observer: TreeObserver | None = None
) -> MemoryBound | None:
    """Validate *limit* for *platform* and pair it with a reader; None when no limit is given.

    Called before spawning, so every refusal leaves nothing running. A *limit* that is not a
    positive ``int`` of bytes raises ValueError (``bool`` included: ``True`` is not a size).
    On Windows, enforcement uses ``JOB_OBJECT_LIMIT_JOB_MEMORY`` (``reader`` is ``None``).
    Unknown platforms and an *observer* without a limit raise ValueError.
    """
    if limit is None:
        if observer is not None:
            raise ValueError(
                "tree_observer= needs memory_limit=: only the memory watchdog walks the tree"
            )
        return None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError(f"memory_limit must be a positive int of bytes, not {limit!r}")
    if platform == "win32":
        return MemoryBound(limit, None, observer)
    factory = _READERS.get(platform)
    if factory is None:
        raise ValueError(f"memory_limit= has no memory reader on {platform!r}")
    return MemoryBound(limit, factory(), observer)


class MemoryWatchdog:
    """A thread that polls *pid*'s tree and kills it once the sum passes *limit*.

    A read that raises kills the tree as well, at once: a watchdog that cannot read can no
    longer hold the bound, and letting the child run on unwatched would fail open. After
    :meth:`stop`, ``breached`` says whether a breach killed, ``peak`` is the largest sum it
    read, and ``error`` is whatever stopped it early: a breach's kill that raised (with
    ``breached`` set) or a read that raised (without). When the kill after a failed read
    raises too, that is ``kill_error``. The thread never raises; the caller decides.

    No kill begins once :meth:`stop` has begun, nor once *unreaped* says the child was reaped:
    the kill checks both under its lock. A reap does not take that lock by itself, so a caller
    reaps the child only once :meth:`stop` has returned, or inside :meth:`kills_held`; either
    way no kill is under way as the reap frees the pid, which could otherwise be reused and a
    late kill reach a stranger. The stream does both. :func:`drain_watched` cannot: its drain
    is ``communicate``, which reaps inside itself, so there a breach kill already under way as
    the child exits may outlast the reap (see that function). Each poll's process count goes
    to *observer*, when one is given.
    """

    def __init__(
        self,
        pid: int,
        limit: int,
        reader: TreeReader,
        kill_tree_fn: _KillTreeFn,
        interval: float = POLL_SECONDS,
        *,
        unreaped: Callable[[], bool] = lambda: True,
        observer: TreeObserver | None = None,
    ) -> None:
        """Watch *pid* against *limit* through *reader*, every *interval* seconds.

        *observer*, when given, is told *pid* at once, before anything can fail or poll.
        """
        if observer is not None:
            observer.pid = pid
        self._pid = pid
        self._unreaped = unreaped
        self._observer = observer
        self._limit = limit
        self._reader = reader
        self._kill_tree_fn = kill_tree_fn
        self._interval = interval
        self._stopped = threading.Event()
        self._kill_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name="bounded_run memory watchdog", daemon=True
        )
        self.breached = False
        self.peak = 0
        self.error: Exception | None = None
        self.kill_error: Exception | None = None

    def start(self) -> None:
        """Begin polling, reading the tree once at once."""
        self._thread.start()

    def stop(self) -> None:
        """Stop polling, so no kill begins after this, and wait, bounded, for the thread.

        A kill already under way holds the lock, so it is waited for, up to
        :data:`STOP_JOIN_SECONDS`. Past that the stop is recorded anyway: that kill has begun,
        and each watchdog begins at most one. Harmless twice.
        """
        acquired = self._kill_lock.acquire(timeout=STOP_JOIN_SECONDS)
        self._stopped.set()
        if acquired:
            self._kill_lock.release()
        self._thread.join(timeout=STOP_JOIN_SECONDS)

    @contextlib.contextmanager
    def kills_held(self) -> Iterator[None]:
        """Hold off every kill while the body runs: reap the child in here, not beside a kill.

        A kill already under way is waited for first; one the watchdog wants meanwhile waits
        for the body, then sees *unreaped* false if the body reaped. Keep the body short: a
        breach is not acted on while it runs.
        """
        with self._kill_lock:
            yield

    def _run(self) -> None:
        """Poll until stopped or breached; keep any exception for the caller's thread."""
        try:
            self._watch()
        except (
            Exception
        ) as error:  # handed to drain_watched, which raises it on the run's thread
            self.error = error
            if not self.breached:
                self._kill_after_failed_read()

    def _kill_after_failed_read(self) -> None:
        """Kill the tree the watchdog can no longer read; keep a kill error for the caller."""
        try:
            self._kill_unless_stopped(breach=False)
        except Exception as error:  # the read error stays the cause; this rides along
            self.kill_error = error

    def _kill_unless_stopped(self, *, breach: bool) -> None:
        """Kill the tree, recording a *breach* first, unless the run has ended (see above)."""
        with self._kill_lock:
            if self._stopped.is_set() or not self._unreaped():
                return
            # Recorded before the kill, so the run sees it as soon as the drain returns.
            self.breached = breach
            self._kill_tree_fn(self._pid)

    def _watch(self) -> None:
        """Read the tree each interval; on a breach, kill, then end."""
        while True:
            total, processes = tree_usage(self._pid, self._reader, limit=self._limit)
            self.peak = max(self.peak, total)
            if self._observer is not None:
                self._observer.max_processes = max(
                    self._observer.max_processes, processes
                )
            if total > self._limit:
                self._kill_unless_stopped(breach=True)
                return
            check_root(self._reader, self._pid, self._unreaped, self._stopped.wait)
            if self._stopped.wait(self._interval):
                return


def _start_watchdog(
    watchdog: Callable[[], MemoryWatchdog], abandon: Callable[[], None]
) -> MemoryWatchdog:
    """Create and start a watchdog; if either fails, *abandon* the child before re-raising.

    The child is already running and registered, and nothing else would end it: the error is
    not an interrupt, so the spawn frame's guard lets it pass, and the drain never begins.
    """
    try:
        created = watchdog()
        created.start()
    except Exception:
        abandon()
        raise
    return created


def drain_watched(
    pid: int,
    argv: Sequence[str],
    limit: int,
    reader: TreeReader,
    kill_tree_fn: _KillTreeFn,
    drain: Callable[[], tuple[_Stream, _Stream]],
    abandon: Callable[[], None],
    interval: float = POLL_SECONDS,
    *,
    unreaped: Callable[[], bool] = lambda: True,
    observer: TreeObserver | None = None,
) -> tuple[_Stream, _Stream]:
    """Run *drain* while a :class:`MemoryWatchdog` watches *pid*'s tree; raise on a breach.

    A breach raises :class:`MemoryLimitExceeded` with the drained streams, whether the drain
    returned (the kill ended the child), timed out (the kill failed, chained as the cause, and
    the partial output is carried instead), or reached its output limit too. A read that failed
    raises :class:`MemoryWatchFailed` the same ways, chained to the read error, since the
    watchdog killed the tree it could no longer bound. Otherwise the drain's outcome stands.
    A watchdog that cannot start calls *abandon* (kill the tree and reap the child) first.
    *unreaped* and *observer* go to the watchdog (:class:`MemoryWatchdog`).

    The one reap this cannot order after the watchdog's stop is the drain's own: a
    ``communicate`` reaps the child inside itself, and holding the watchdog's kills around it
    would leave a child that closed its pipes but runs on unbounded. So a breach kill already
    under way as the child exits can outlast its reap. No later kill begins (*unreaped* turns
    false), and the POSIX tree kill refuses a root pid that a stranger holds outside a group
    of its own; only a stranger that both took the freed pid and leads a group under it
    within that one kill would be reached.
    """
    watchdog = _start_watchdog(
        lambda: MemoryWatchdog(
            pid,
            limit,
            reader,
            kill_tree_fn,
            interval,
            unreaped=unreaped,
            observer=observer,
        ),
        abandon,
    )
    try:
        stdout, stderr = drain()
    except (subprocess.TimeoutExpired, OutputLimitExceeded) as expired:
        watchdog.stop()
        outcome = verdict(watchdog, argv, limit, expired.output, expired.stderr)
        if outcome is None:
            raise
        raise outcome from watchdog.error
    finally:
        watchdog.stop()
    outcome = verdict(watchdog, argv, limit, stdout, stderr)
    if outcome is not None:
        raise outcome from watchdog.error
    return stdout, stderr


def verdict(
    watchdog: Watchdog,
    argv: Sequence[str],
    limit: int,
    stdout: _Output,
    stderr: _Output,
) -> subprocess.SubprocessError | None:
    """What the stopped *watchdog* makes the run raise, with what it captured; None if nothing."""
    if watchdog.breached:
        return MemoryLimitExceeded(argv, limit, watchdog.peak, stdout, stderr)
    if watchdog.error is not None:
        return MemoryWatchFailed(
            argv, limit, stdout, stderr, watchdog.kill_error, watchdog.error
        )
    return None

"""How long ``--mode status`` may wait, and for which read.

Whoever runs status kills it past a limit of their own (Watchpost, 90 seconds), and a killed
status prints nothing, not even the failed run it had already read from a file. The bounds a
run needs are far longer, 900 s for one git command. So status's reads share one budget:
:data:`STATUS_SHARES_S` splits it among them in the order they are taken, and each may use
its own share and whatever the ones before it left, so a read that hangs never takes the
time of those after it. The kill of a command that outlived its bound, and the interpreter's
own start, come out of what is left of the 90.

A read that ran out of time is ``late``, and one whose turn came with no time left was never
started, so ``unchecked`` as well. Only status uses this: a run, an install and a restore
keep the bounds in backup_proc.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from itertools import accumulate
from pathlib import Path

from backup_fs import ReadTimedOut
from backup_promote import read_manifest_or_late
from backup_proc import TIMEOUT_RC, RunCmd, ran_out

READ_CHECKOUT = "checkout"
READ_AGENT = "agent"
READ_MANIFEST = "manifest"
READ_UPLOAD = "upload"
#: Each read's own seconds, in the order status takes them: 70 in all. Git's is the largest
#: because it asks three questions, and going first it has nothing left over to use.
STATUS_SHARES_S = (
    (READ_CHECKOUT, 25.0),
    (READ_AGENT, 15.0),
    (READ_MANIFEST, 15.0),
    (READ_UPLOAD, 15.0),
)


class StatusTime:
    """The cut-off of each of status's reads on one clock, and the reads it ran out for."""

    def __init__(self, run: RunCmd, clock: Callable[[], float]) -> None:
        """Start the budget now, for commands through *run*, on *clock*'s seconds."""
        self._run = run
        self._clock = clock
        ends = accumulate(share for _, share in STATUS_SHARES_S)
        started = clock()
        self._cutoffs = {
            name: started + end
            for (name, _), end in zip(STATUS_SHARES_S, ends, strict=True)
        }
        self._late: set[str] = set()
        self._tried: set[str] = set()

    @property
    def late(self) -> "frozenset[str]":
        """The reads that ran out of time, so far."""
        return frozenset(self._late)

    @property
    def unchecked(self) -> "frozenset[str]":
        """The late reads that had no time left even to start."""
        return frozenset(self._late - self._tried)

    def runner(self, name: str) -> RunCmd:
        """The runner the read *name* goes through, each command clamped to its cut-off."""

        def clamped(
            argv: Sequence[str], cwd: "Path | None", timeout: float
        ) -> "tuple[int, str, str]":
            bound = self._bound(name, timeout)
            if bound is None:
                return TIMEOUT_RC, "", f"no time left to start {argv[0]}"
            reply = self._run(argv, cwd, bound)
            if ran_out(reply[0]):
                self._late.add(name)
            return reply

        return clamped

    def read_manifest(self, path: Path, timeout: float) -> "bytes | None":
        """The manifest at *path*, as status reads one, clamped to its cut-off.

        Raises ReadTimedOut past the bound, or when no time was left to start.
        """
        bound = self._bound(READ_MANIFEST, timeout)
        if bound is None:
            raise ReadTimedOut
        return read_manifest_or_late(path, bound)

    def _bound(self, name: str, timeout: float) -> "float | None":
        """*timeout* cut to what *name* has left; None, noted as late, when nothing is."""
        remaining = self._cutoffs[name] - self._clock()
        if remaining <= 0:
            self._late.add(name)
            return None
        self._tried.add(name)
        return min(timeout, remaining)

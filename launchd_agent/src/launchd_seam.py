"""The host seam launchd_agent runs launchctl through, its errors, and a cap on one call.

Why this exists
---------------
Every launchctl call goes through a :class:`Launchctl`, so a test scripts launchd and never
reaches it. The seam lives apart from launchd_agent's verbs because nothing in it runs
launchctl: it is the shape of a host, the two errors a verb raises, and :func:`capped`, which
hands a caller with a short budget of its own a host whose calls are shorter.

Entry point assumptions
-----------------------
Import-only and private to launchd_agent, which re-exports every public name here: callers
import these from launchd_agent, never from this module.
"""

from __future__ import annotations

import dataclasses
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

#: The bound on one launchctl call made while a session is opening, passed to :func:`capped`.
#: Such a check delays the person waiting for it, so it gives up early and reports unknown,
#: where a tray or a command waits launchd_agent's own, longer bound.
SESSION_CALL_TIMEOUT_S: Final = 10.0
#: The exit code of a tool's status or session check that a timeout of its own is the only
#: thing wrong with: the conventional "temporary failure, try again" (sysexits' EX_TEMPFAIL).
#: Any other problem beside the timeout keeps its own code, so a reader takes this one as no
#: answer yet, never as a fault.
EXIT_TIMED_OUT: Final = 75
#: Runs one argv under a timeout in seconds and returns the completed process.
RunCmd = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


class LaunchdError(Exception):
    """launchd did not settle in the wanted state, or answered unknown."""


class LaunchdTimeout(LaunchdError):
    """A launchctl call ran past its bound: launchd was slow, and refused nothing.

    Raised only for the runner's own ``subprocess.TimeoutExpired``, so a caller that treats a
    late answer apart from a failed one catches this first and never reads message text.
    """


@dataclass(frozen=True)
class Launchctl:
    """The host facts every step uses: how to run launchctl, the uid, and time."""

    #: Runs an argv under a timeout in seconds; raises ``subprocess.TimeoutExpired`` on expiry.
    run: RunCmd
    #: The uid whose GUI domain the agent is loaded into.
    uid: int
    clock: Callable[[], float]
    sleep: Callable[[float], None]


def capped(ctl: Launchctl, limit_s: float) -> Launchctl:
    """*ctl* with every call bounded at *limit_s* seconds, or at its own bound when shorter.

    For a caller whose own budget is shorter than launchd_agent's bound on one call, such as a
    session-start hook (``SESSION_CALL_TIMEOUT_S``): the call gives up inside that budget,
    so the caller still reports, rather than being stopped from outside with nothing said.
    """

    def run(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        return ctl.run(argv, min(timeout, limit_s))

    return dataclasses.replace(ctl, run=run)

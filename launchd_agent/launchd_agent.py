"""Install, uninstall and read a user LaunchAgent, each step confirmed by launchd's own answer.

Why this exists
---------------
Every scheduled job in the workspace that runs under launchd repeats one sequence: write the
plist, boot out any loaded copy, wait until launchd says it is gone, bootstrap the new one, and
wait until launchd says it is loaded. This module is that sequence written once. It decides
nothing about what an agent runs: the caller hands it a label, a plist path and the plist bytes.

``launchctl print`` has three answers, not two: exit 0 is loaded, 113 is absent, and anything
else (a timeout and a missing launchctl included) is unknown. An unknown answer ends a wait at
once with :class:`LaunchdError`; it is never taken for either settled answer, and polling it
would only hide its exit code behind the deadline.

``bootout`` is not instantaneous, so install waits for absent before bootstrapping the same
label, and then waits for loaded whatever bootstrap exited: a bootstrap racing the old
instance's teardown can exit non-zero while launchd goes on to load the agent, so the read-back,
not the exit code, is the confirmation. Install also clears a switched-off override before
its bootstrap, since a disabled label is never loaded: installing means on. The plist is
written before anything is unloaded, so a failure never leaves the old agent gone with no
plist to retry from. Uninstall removes the plist
only once launchd confirms the agent absent: until then the plist is what a retry needs.

Entry point assumptions
-----------------------
Import-only: no CLI and no output. Every launchctl call goes through the :class:`Launchctl`
handed in, so a test scripts launchd and never reaches it; :func:`real_launchctl` is the one
host seam. The shared libraries it imports are found by a bounded upward search from this
file, which looks for each library in its own folder and its parent.
"""

from __future__ import annotations

import enum
import os
import plistlib
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn

#: The shared libraries this module reaches: the atomic file replacement, the bounded
#: subprocess runner, and the scheduler artifacts whose label rule a plist must pass.
_LIBRARIES: Final = ("atomic_write", "bounded_run", "os_schedule_gen")
#: How many of the starting file's ancestors the search reads: its own folder and its
#: parent. Each library is a sibling of this module's folder in both layouts it ships in,
#: ``<repo>/utilities/<name>`` and an export's ``<root>/<name>``, so the parent finds it
#: in either. Stopping there means that in an export the search never reads above the
#: export root, where a same-named folder beside a clone would be imported.
_ANCESTORS_SEARCHED: Final = 2


def _nearest_library(name: str, start: Path) -> Path | None:
    """The nearest folder above *start* holding ``<name>.py``, if any.

    Each ancestor is tried as ``<ancestor>/<name>``, and only the first
    ``_ANCESTORS_SEARCHED`` ancestors are read: its own folder and its parent.
    """
    for ancestor in list(start.parents)[:_ANCESTORS_SEARCHED]:
        folder = ancestor / name
        if (folder / f"{name}.py").is_file():
            return folder
    return None


sys.path += [
    str(folder)
    for name in _LIBRARIES
    for folder in [_nearest_library(name, Path(__file__).resolve())]
    if folder is not None
]
# The private text readers and plist builder live in src/, re-exported below.
sys.path.append(str(Path(__file__).resolve().parent / "src"))

import atomic_write  # noqa: E402 - import follows the sys.path bootstrap above
import os_schedule_gen  # noqa: E402 - same bootstrap
from bounded_run import run_bounded  # noqa: E402 - same bootstrap

# Re-exported: callers import these from this module, never from its private src/.
from os_schedule_gen import ASSOCIATED_KEY as ASSOCIATED_KEY  # noqa: E402 - same bootstrap
from os_schedule_gen import NO_APPS as NO_APPS  # noqa: E402 - same bootstrap
from os_schedule_gen import associated_entry as associated_entry  # noqa: E402 - same bootstrap
from launchd_plist import KEEP_ALIVE_ALWAYS as KEEP_ALIVE_ALWAYS  # noqa: E402 - same bootstrap
from launchd_plist import PLIST_PARSE_ERRORS  # noqa: E402 - same bootstrap
from launchd_plist import PROCESS_TYPE_BACKGROUND as PROCESS_TYPE_BACKGROUND  # noqa: E402 - same bootstrap
from launchd_plist import PROCESS_TYPE_INTERACTIVE as PROCESS_TYPE_INTERACTIVE  # noqa: E402 - same bootstrap
from launchd_plist import PROCESS_TYPE_STANDARD as PROCESS_TYPE_STANDARD  # noqa: E402 - same bootstrap
from launchd_plist import PROCESS_TYPES as PROCESS_TYPES  # noqa: E402 - same bootstrap
from launchd_plist import RESTART_AFTER_FAILURE as RESTART_AFTER_FAILURE  # noqa: E402 - same bootstrap
from launchd_plist import KeepAlivePolicy as KeepAlivePolicy  # noqa: E402 - same bootstrap
from launchd_paths import stable_path as stable_path  # noqa: E402 - same bootstrap
from launchd_plist import build_keepalive_plist as build_keepalive_plist  # noqa: E402 - same bootstrap
from launchd_seam import EXIT_TIMED_OUT as EXIT_TIMED_OUT  # noqa: E402 - same bootstrap
from launchd_seam import SESSION_CALL_TIMEOUT_S as SESSION_CALL_TIMEOUT_S  # noqa: E402 - same bootstrap
from launchd_seam import Launchctl as Launchctl  # noqa: E402 - same bootstrap
from launchd_seam import LaunchdError as LaunchdError  # noqa: E402 - same bootstrap
from launchd_seam import LaunchdTimeout as LaunchdTimeout  # noqa: E402 - same bootstrap
from launchd_seam import RunCmd as RunCmd  # noqa: E402 - same bootstrap
from launchd_seam import capped as capped  # noqa: E402 - same bootstrap
from launchd_text import LWCR_CDHASH_REASON as LWCR_CDHASH_REASON  # noqa: E402 - same bootstrap
from launchd_text import LwcrKey as LwcrKey  # noqa: E402 - same bootstrap
from launchd_text import PrintFields as PrintFields  # noqa: E402 - same bootstrap
from launchd_text import disabled_entry_value as _disabled_entry_value  # noqa: E402 - same bootstrap
from launchd_text import lwcr_key as lwcr_key  # noqa: E402 - same bootstrap
from launchd_text import parse_daily_at as parse_daily_at  # noqa: E402 - same bootstrap
from launchd_text import parse_disabled as parse_disabled  # noqa: E402 - same bootstrap
from launchd_text import print_fields as print_fields  # noqa: E402 - same bootstrap

#: The launchd control tool, by absolute path so an agent's minimal PATH cannot shadow it.
LAUNCHCTL: Final = "/bin/launchctl"
#: ``launchctl print``'s exit for a service its domain does not hold.
PRINT_ABSENT_RC: Final = 113
#: The bound on any one launchctl call. launchd answers in milliseconds at rest, but on a
#: machine loaded with builds an answer can take tens of seconds and is still a good one.
LAUNCHCTL_TIMEOUT_S: Final = 60.0
#: How long one wait for launchd to settle may take before the operation fails: one whole slow
#: call, and time to read again after it.
DEFAULT_DEADLINE_S: Final = LAUNCHCTL_TIMEOUT_S + 30.0
#: The pause between two reads of an agent's state while waiting.
POLL_S: Final = 0.5
#: The plist mode: readable by launchd and the owner's tools, writable by the owner only.
_PLIST_MODE: Final = 0o644
#: Upper bound on an installed LaunchAgent plist read into memory (1 MiB).
_MAX_PLIST_BYTES: Final = 1024 * 1024


class AgentState(enum.Enum):
    """What one ``launchctl print`` says about an agent."""

    LOADED = "loaded"
    ABSENT = "absent"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ServicePrint:
    """One ``launchctl print``: its state, its stdout when loaded, and why when unknown."""

    state: AgentState
    #: The print's stdout when the agent is loaded, and ``""`` for any other state.
    stdout: str
    #: Why the state is unknown, and ``""`` for a settled state.
    why: str
    #: True when the state is unknown only because launchctl ran past its bound.
    timed_out: bool = False


def lwcr_needs_attention(reading: ServicePrint) -> bool:
    """Whether *reading* is a loaded agent whose LWCR keys on its program's cdhash."""
    loaded = reading.state is AgentState.LOADED
    return loaded and lwcr_key(reading.stdout) is LwcrKey.CDHASH


def service_target(uid: int, label: str) -> str:
    """The agent's service target in *uid*'s GUI domain: ``gui/<uid>/<label>``.

    Raises ValueError for a label os_schedule_gen would refuse as a plist file name, the rule
    :func:`build_keepalive_plist` applies: a ``/`` would name another target, and a leading
    ``-`` would read as an option. Every verb here builds its target through this, so each
    refuses such a label before launchctl runs.
    """
    # The plist path is computed only for the check it makes, as build_keepalive_plist does.
    os_schedule_gen.launchd_plist_path(Path(), label)
    return f"{_domain(uid)}/{label}"


def _domain(uid: int) -> str:
    """*uid*'s GUI domain, which bootstrap loads a plist into."""
    return f"gui/{uid}"


def kickstart_argv(uid: int, label: str) -> list[str]:
    """The command that starts the agent now, as launchd would; this module never runs it."""
    return [LAUNCHCTL, "kickstart", service_target(uid, label)]


def print_service(ctl: Launchctl, label: str) -> ServicePrint:
    """One bounded ``launchctl print`` of *label*, kept whole.

    The stdout is kept only on exit 0, since only a loaded agent's print describes it; an
    unknown answer carries its reason: a timeout, a launchctl that cannot run, or the exit
    code with stderr's first line. A timeout is also marked ``timed_out``, so a caller can
    tell a slow launchd from a failing one without reading the reason's text.
    """
    argv = [LAUNCHCTL, "print", service_target(ctl.uid, label)]
    try:
        done = ctl.run(argv, LAUNCHCTL_TIMEOUT_S)
    except subprocess.TimeoutExpired as error:
        # The bound that ran out, which a caller may have made shorter than this module's.
        why = f"timed out after {error.timeout:g} s"
        return ServicePrint(AgentState.UNKNOWN, "", why, timed_out=True)
    except OSError as error:
        # A missing or unrunnable launchctl is an unknown answer too, never a settled one.
        return ServicePrint(AgentState.UNKNOWN, "", f"could not run: {error}")
    if done.returncode == 0:
        return ServicePrint(AgentState.LOADED, done.stdout, "")
    if done.returncode == PRINT_ABSENT_RC:
        return ServicePrint(AgentState.ABSENT, "", "")
    lines = done.stderr.strip().splitlines()
    first = f": {lines[0]}" if lines else ""
    return ServicePrint(AgentState.UNKNOWN, "", f"exit {done.returncode}{first}")


def agent_state(ctl: Launchctl, label: str) -> AgentState:
    """Loaded, absent or unknown, from one ``launchctl print``."""
    return print_service(ctl, label).state


def _raise_unknown(label: str, reading: ServicePrint) -> NoReturn:
    """Raise for an unknown *reading*: LaunchdTimeout when it was only late."""
    kind = LaunchdTimeout if reading.timed_out else LaunchdError
    raise kind(f"{label}: launchctl print answered unknown ({reading.why})")


def wait_for(
    ctl: Launchctl,
    label: str,
    wanted: AgentState,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> None:
    """Poll every ``POLL_S`` until launchd reports *wanted*.

    Raises LaunchdError at once on an unknown answer, naming its exit code and stderr's first
    line (LaunchdTimeout when the read timed out), and at the deadline naming the state still
    read. Raises ValueError when *wanted* is unknown, which is not an answer to wait for.
    """
    if wanted is AgentState.UNKNOWN:
        raise ValueError("a wait needs loaded or absent, not unknown")
    deadline = ctl.clock() + deadline_s
    while True:
        reading = print_service(ctl, label)
        if reading.state is wanted:
            return
        if reading.state is AgentState.UNKNOWN:
            _raise_unknown(label, reading)
        if ctl.clock() >= deadline:
            raise LaunchdError(
                f"{label}: still {reading.state.value} after {deadline_s:g} s"
            )
        ctl.sleep(POLL_S)


def _run_unchecked(
    ctl: Launchctl, argv: list[str], *, label: str
) -> subprocess.CompletedProcess[str] | None:
    """Run a launchctl verb whose exit is not the check: the read-back after it is.

    Returns the completed process, kept only to explain a read-back that fails, or None on a
    timeout, which is ignored for the same reason: the wait that follows reads the real state.
    Raises LaunchdError, chained to the OSError, when launchctl cannot be run at all: no
    read-back could follow, and a caller reports one LaunchdError rather than a traceback.
    It leads with *label*, as every LaunchdError does, since not every verb's argv names
    the agent (bootstrap's names only the domain and the plist).
    """
    try:
        return ctl.run(argv, LAUNCHCTL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None
    except OSError as error:
        raise LaunchdError(
            f"{label}: could not run launchctl {argv[1]}: {error}"
        ) from error


def _run_checked(
    ctl: Launchctl, argv: list[str], *, label: str
) -> subprocess.CompletedProcess[str]:
    """Run a launchctl verb that must exit 0, and return its completed process.

    Raises LaunchdTimeout when it ran past its bound, and LaunchdError when it failed.
    """
    done = _run_unchecked(ctl, argv, label=label)
    if done is None:
        raise LaunchdTimeout(f"{label}: launchctl {argv[1]} timed out")
    if done.returncode != 0:
        raise LaunchdError(f"{label}: launchctl {argv[1]} failed")
    return done


def _bootstrap_failure(done: subprocess.CompletedProcess[str] | None) -> str | None:
    """What a non-zero bootstrap said, its exit and first output line, or None."""
    if done is None or done.returncode == 0:
        return None
    lines = (done.stderr.strip() or done.stdout.strip()).splitlines()
    first = lines[0] if lines else ""
    return f"launchctl bootstrap failed (exit {done.returncode}): {first}"


def _wait_loaded(
    ctl: Launchctl,
    label: str,
    done: subprocess.CompletedProcess[str] | None,
    deadline_s: float,
) -> None:
    """Wait for *label* to read LOADED, attaching *done*'s bootstrap error if it fails."""
    try:
        wait_for(ctl, label, AgentState.LOADED, deadline_s)
    except LaunchdError as error:
        failure = _bootstrap_failure(done)
        if failure is None:
            raise
        raise LaunchdError(f"{error}; {failure}") from error


def install_agent(
    ctl: Launchctl,
    *,
    label: str,
    plist_path: Path,
    plist: bytes,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> None:
    """Write *plist*, replace any loaded copy of *label*, and confirm launchd loaded it.

    Raises ValueError for a label :func:`service_target` refuses, before anything is written;
    OSError when the plist cannot be written (nothing is unloaded then); and LaunchdError when
    launchd does not settle, when the plist stays written, so re-running install recovers.
    """
    target = service_target(ctl.uid, label)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write.replace_bytes(plist_path, plist, mode=_PLIST_MODE)
    # A first install has nothing to boot out, so its exit is ignored.
    _run_unchecked(ctl, [LAUNCHCTL, "bootout", target], label=label)
    wait_for(ctl, label, AgentState.ABSENT, deadline_s)
    # Installing means on: launchd never loads a label its override record has disabled,
    # however often it is bootstrapped, so the override is cleared and confirmed first.
    _checked(ctl, "enable", label)
    # Bootstrap's exit codes are unreliable; the read-back below is the confirmation. A
    # non-zero exit is kept only to explain an agent that then never loads.
    done = _run_unchecked(
        ctl, [LAUNCHCTL, "bootstrap", _domain(ctl.uid), str(plist_path)], label=label
    )
    _wait_loaded(ctl, label, done, deadline_s)


def uninstall_agent(
    ctl: Launchctl,
    *,
    label: str,
    plist_path: Path,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> None:
    """Unload *label*, and remove its plist only once launchd confirms the agent gone.

    An absent plist is not an error. Raises LaunchdError, keeping the plist for a retry, when
    launchd still reports the agent or answers unknown.
    """
    stop_agent(ctl, label=label, deadline_s=deadline_s)
    plist_path.unlink(missing_ok=True)


def stop_agent(
    ctl: Launchctl, *, label: str, deadline_s: float = DEFAULT_DEADLINE_S
) -> None:
    """Unload *label* and wait until launchd confirms it gone, leaving its plist in place.

    For a caller that replaces what the agent runs before loading it again: the plist stays,
    so a failure between the stop and the next load still reads as an installed agent.
    Raises LaunchdError when launchd still reports the agent or answers unknown.
    """
    # An agent that was never loaded makes bootout fail; the wait is the check.
    _run_unchecked(
        ctl, [LAUNCHCTL, "bootout", service_target(ctl.uid, label)], label=label
    )
    wait_for(ctl, label, AgentState.ABSENT, deadline_s)


def is_disabled(ctl: Launchctl, label: str) -> bool:
    """Whether launchd's own override record has *label* disabled, which survives a login.

    Raises ValueError for a label :func:`service_target` refuses, and LaunchdError when
    ``print-disabled`` fails (LaunchdTimeout when it times out): an unread switch is never
    taken for either answer.
    """
    service_target(ctl.uid, label)  # validates the label before it reaches launchctl
    argv = [LAUNCHCTL, "print-disabled", _domain(ctl.uid)]
    done = _run_checked(ctl, argv, label=label)
    parsed = parse_disabled(done.stdout)
    if label in parsed:
        return parsed[label]
    raw = _disabled_entry_value(done.stdout, label)
    if raw is not None:
        raise LaunchdError(
            f"{label}: launchctl print-disabled returned unrecognized state {raw!r}"
        )
    return False


def _checked(ctl: Launchctl, verb: str, label: str) -> None:
    """Run one ``launchctl <verb> gui/<uid>/<label>`` that must succeed."""
    _run_checked(ctl, [LAUNCHCTL, verb, service_target(ctl.uid, label)], label=label)


def _wait_switch(ctl: Launchctl, label: str, disabled: bool, deadline_s: float) -> None:
    """Poll ``print-disabled`` every ``POLL_S`` until *label* reads *disabled*.

    The override write is not promised to be visible on the very next read, so one read
    would fail a switch that took; raises LaunchdError at the deadline, as wait_for does.
    """
    deadline = ctl.clock() + deadline_s
    while is_disabled(ctl, label) is not disabled:
        if ctl.clock() >= deadline:
            was = "enabled" if disabled else "disabled"
            verb = "disable" if disabled else "enable"
            raise LaunchdError(f"{label} still reads {was} after launchctl {verb}")
        ctl.sleep(POLL_S)


def disable_agent(
    ctl: Launchctl,
    *,
    label: str,
    deadline_s: float = DEFAULT_DEADLINE_S,
    unload: bool = True,
) -> None:
    """Disable *label* in launchd's override record, keeping its plist, then confirm it.

    The switch is polled until it reads disabled, by *deadline_s*. With *unload* it is
    also booted out and waited gone. An agent disabling ITSELF passes
    ``unload=False``: a bootout would kill it before it could confirm.
    """
    _checked(ctl, "disable", label)
    if unload:
        stop_agent(ctl, label=label, deadline_s=deadline_s)
    _wait_switch(ctl, label, True, deadline_s)


def enable_agent(
    ctl: Launchctl,
    *,
    label: str,
    plist_path: Path,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> None:
    """Enable *label*, load its installed plist if it is not loaded, and confirm both.

    The switch is polled until it reads enabled, by *deadline_s*. Raises LaunchdError,
    before launchctl runs, when no plist is installed at *plist_path*.
    """
    if plist_path.is_symlink() or not plist_path.is_file():
        raise LaunchdError(
            f"{label}: no installed plist at {plist_path}; install it first"
        )
    _checked(ctl, "enable", label)
    reading = print_service(ctl, label)
    if reading.state is AgentState.UNKNOWN:
        _raise_unknown(label, reading)
    if reading.state is AgentState.ABSENT:
        argv = [LAUNCHCTL, "bootstrap", _domain(ctl.uid), str(plist_path)]
        # As in install_agent, the read-back below, not bootstrap's exit, is the check.
        done = _run_unchecked(ctl, argv, label=label)
        _wait_loaded(ctl, label, done, deadline_s)
    _wait_switch(ctl, label, False, deadline_s)


#: What a corrupt plist raises, under the name signed_app reads it by.
_PLIST_PARSE_ERRORS: Final = PLIST_PARSE_ERRORS


def installed_plist(path: Path) -> dict[str, object] | None:
    """The installed plist at *path* as a dict, or None when none is installed.

    A plist whose top level is not a dictionary is no agent's, so it reads as None too.
    Raises LaunchdError for a symlink, oversized, unreadable, or corrupt plist.
    """
    try:
        raw = atomic_write.read_bytes_nofollow(path, max_bytes=_MAX_PLIST_BYTES).data
    except FileNotFoundError:
        return None
    except OSError as error:
        raise LaunchdError(
            f"the installed plist {path} is unreadable: {error}"
        ) from error
    try:
        loaded = plistlib.loads(raw)
    except _PLIST_PARSE_ERRORS as error:
        raise LaunchdError(
            f"the installed plist {path} is unreadable: {error}"
        ) from error
    return loaded if isinstance(loaded, dict) else None


def real_launchctl() -> Launchctl:  # pragma: no cover - real host seam
    """The Launchctl of this process: the real launchctl, its own uid, and real time."""
    if sys.platform != "darwin":
        raise LaunchdError("launchd exists only on macOS")
    return Launchctl(
        run=lambda argv, timeout: run_bounded(argv, timeout=timeout),
        uid=os.getuid(),
        clock=time.monotonic,
        sleep=time.sleep,
    )

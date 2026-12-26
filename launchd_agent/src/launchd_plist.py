"""The plist launchd_agent writes for a kept-alive agent, and the policies it takes.

Why this exists
---------------
Building the plist runs no launchctl; it only turns a caller's choices into the bytes the
install writes. It lives apart from launchd_agent, beside the other launchctl-free half in
``launchd_text``.

Entry point assumptions
-----------------------
Import-only and private to launchd_agent, which puts ``os_schedule_gen`` on ``sys.path``
before importing this and re-exports every public name here: callers import these from
launchd_agent, never from this module.
"""

from __future__ import annotations

import plistlib
import re
import struct
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Final, Union
from xml.parsers.expat import ExpatError

import os_schedule_gen

#: What ``plistlib.loads`` raises for a corrupt file: its own InvalidFileException, expat's
#: error, and unwrapped XML/binary/nesting errors (LookupError covers IndexError and KeyError).
PLIST_PARSE_ERRORS: Final = (
    plistlib.InvalidFileException,
    ExpatError,
    ValueError,
    OverflowError,
    RecursionError,
    struct.error,
    LookupError,
    AttributeError,
)
#: A valid POSIX environment variable name for LaunchAgent ``EnvironmentVariables``.
_ENV_KEY: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
#: Dynamic-linker variable prefix refused in LaunchAgent environments.
_DYLD_PREFIX: Final = "DYLD_"

#: The pause launchd keeps between two starts of a kept-alive agent that keeps exiting.
_THROTTLE_S: Final = 10
#: An agent's restart policy, the plist's ``KeepAlive`` value: ``True`` restarts it after
#: every exit, and a dictionary of launchd's conditions restarts it only when they hold.
KeepAlivePolicy = Union[bool, Mapping[str, bool]]
#: Restart after every exit, a clean one included: for a server that should never stop.
KEEP_ALIVE_ALWAYS: Final[KeepAlivePolicy] = True
#: Restart only after a nonzero exit or a crash, so an agent that exits 0 stays stopped
#: until its next load: for one that ends a refusal no restart can cure that way.
RESTART_AFTER_FAILURE: Final[Mapping[str, bool]] = MappingProxyType(
    {"SuccessfulExit": False}
)
#: ``ProcessType`` for a job that does work nobody waits on: launchd may throttle its CPU
#: and I/O. The default, so every caller before the option keeps its plist.
PROCESS_TYPE_BACKGROUND: Final = "Background"
#: ``ProcessType`` for a server other programs wait on: ordinary priority, unthrottled, the
#: same as no ``ProcessType`` at all.
PROCESS_TYPE_STANDARD: Final = "Standard"
#: ``ProcessType`` for an app a person clicks: the resource limits an app gets, unthrottled.
PROCESS_TYPE_INTERACTIVE: Final = "Interactive"
#: Every ``ProcessType`` launchd.plist(5) documents; anything else is refused.
PROCESS_TYPES: Final = frozenset(
    {
        PROCESS_TYPE_BACKGROUND,
        PROCESS_TYPE_STANDARD,
        "Adaptive",
        PROCESS_TYPE_INTERACTIVE,
    }
)


def build_keepalive_plist(
    *,
    label: str,
    program_arguments: Sequence[str],
    working_directory: str,
    log_paths: tuple[str, str],
    path_value: str,
    keep_alive: KeepAlivePolicy = KEEP_ALIVE_ALWAYS,
    process_type: str = PROCESS_TYPE_BACKGROUND,
    environment: Mapping[str, str] = os_schedule_gen.NO_ENVIRONMENT,
    apps: Sequence[str] = os_schedule_gen.NO_APPS,
) -> bytes:
    """The plist of an agent launchd starts at load and restarts as *keep_alive* says.

    *log_paths* is stdout's file then stderr's; launchd opens them at spawn and does not create
    their folder. *path_value* is the agent's whole PATH, since launchd's own is minimal; an
    empty one writes no PATH, so launchd's own stands rather than a blanked one.
    *keep_alive* is the restart policy: after every exit by default, or a dictionary of
    launchd's conditions such as `RESTART_AFTER_FAILURE`. *process_type* is the plist's
    ``ProcessType``, `PROCESS_TYPE_BACKGROUND` by default; `PROCESS_TYPE_STANDARD` suits a
    server other programs wait on, and `PROCESS_TYPE_INTERACTIVE` an app a person clicks.
    *environment* holds further variables, written beside PATH; both are merged by
    ``os_schedule_gen.launchd_environment``, as that tool's own launchd plist merges them.
    *apps* names the app the agent belongs to, written as ``AssociatedBundleIdentifiers``;
    none, the default, writes no key and changes no byte.
    Raises ValueError for a label os_schedule_gen would refuse as a plist file name, for a
    *process_type* outside `PROCESS_TYPES`, and for an *environment* naming PATH, which
    *path_value* alone sets.
    """
    os_schedule_gen.launchd_plist_path(Path(), label)
    if not program_arguments:
        raise ValueError("program_arguments must not be empty")
    if process_type not in PROCESS_TYPES:
        raise ValueError(
            f"ProcessType {process_type!r} is not one of {sorted(PROCESS_TYPES)}"
        )
    _validate_environment(environment)
    variables = os_schedule_gen.launchd_environment(path_value, environment)
    stdout_path, stderr_path = log_paths
    return plistlib.dumps(
        {
            "Label": label,
            "ProgramArguments": list(program_arguments),
            "WorkingDirectory": working_directory,
            "RunAtLoad": True,
            # plistlib writes a dict, not a read-only view of one.
            "KeepAlive": (
                keep_alive if isinstance(keep_alive, bool) else dict(keep_alive)
            ),
            "ThrottleInterval": _THROTTLE_S,
            "ProcessType": process_type,
            "StandardOutPath": stdout_path,
            "StandardErrorPath": stderr_path,
            "EnvironmentVariables": variables,
            **os_schedule_gen.associated_entry(apps),
        }
    )


def _validate_environment(environment: Mapping[str, str]) -> None:
    """Refuse malformed keys, ``DYLD_*`` loader overrides, and NUL values."""
    for key, value in environment.items():
        if _ENV_KEY.fullmatch(key) is None:
            raise ValueError(f"invalid environment variable name: {key!r}")
        if key.upper().startswith(_DYLD_PREFIX):
            raise ValueError(
                f"environment variable {key!r} is not allowed in a LaunchAgent plist"
            )
        if "\x00" in value:
            raise ValueError(
                f"environment variable {key!r} value must not contain NUL bytes"
            )

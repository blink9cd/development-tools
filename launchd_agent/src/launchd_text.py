"""The pure readers of launchd's text: ``launchctl print``, ``print-disabled``, and ``HH:MM``.

Why this exists
---------------
launchd_agent runs launchctl; this module only reads what it printed, or what a config says,
and runs nothing. Keeping it apart puts every parser of an undocumented launchctl format in
one place, so a format drift across macOS releases is re-checked here rather than hunted for.

Entry point assumptions
-----------------------
Import-only and private to launchd_agent, which re-exports every public name here: callers
import these from launchd_agent, never from this module.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass
from typing import Final

#: A top-level field of a loaded agent's ``launchctl print``: one tab deep, ``key = value``.
#: A nested block's fields are deeper, and are never the agent's own.
_PRINT_FIELD: Final = re.compile(r"^\t(?P<key>[^\t=][^=]*?) = (?P<value>.*)$")
#: A number at the start of a field's value, before any words (``78: EX_CONFIG``).
_LEADING_NUMBER: Final = re.compile(r"^-?\d+")
#: One ``"<label>" => <token>`` entry of ``launchctl print-disabled``.
_DISABLED_ENTRY: Final = re.compile(r'^\s*"(?P<label>[^"]+)"\s*=>\s*(?P<value>\S+)\s*$')
#: The words launchd has printed for a switch, across macOS releases, and what each means.
_DISABLED_WORDS: Final = {
    "disabled": True,
    "true": True,
    "enabled": False,
    "false": False,
}
#: A daily time on a 24-hour clock, two digits each. ``\Z``, not ``$``, so a trailing
#: newline is refused rather than matched.
_DAILY_AT: Final = re.compile(r"^(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d)\Z")


@dataclass(frozen=True)
class PrintFields:
    """What a loaded agent's print says of its process; None for a field it lacks.

    ``launchctl print``'s text is not a documented format, so a caller treats a None as
    no signal, never as a fault.
    """

    #: The ``state`` field: ``running``, ``not running``, and the like.
    state: str | None
    #: The ``last exit code`` field as a number; None before the first exit.
    last_exit_code: int | None
    #: The ``last terminating signal`` field's text, when a signal ended the process.
    last_signal: str | None
    #: The ``pid`` field: the running process's id.
    pid: int | None
    #: The ``runs`` field: how many times launchd has started the job.
    runs: int | None


def _leading_number(value: str | None) -> int | None:
    """The number *value* starts with, words after it dropped; None when it has none."""
    match = _LEADING_NUMBER.match(value or "")
    return int(match.group()) if match is not None else None


def print_fields(stdout: str) -> PrintFields:
    """The state, last exit code, last signal, pid, and runs in a loaded agent's print.

    Only top-level fields count, one tab deep, and the first of a repeated key wins. A number
    field reads the number its value starts with, so ``78: EX_CONFIG`` is 78, and one that
    starts with none (``(never exited)``, ``many``) is None.
    """
    fields: dict[str, str] = {}
    for line in stdout.splitlines():
        match = _PRINT_FIELD.match(line)
        if match is not None:
            fields.setdefault(match.group("key"), match.group("value").strip())
    return PrintFields(
        state=fields.get("state"),
        last_exit_code=_leading_number(fields.get("last exit code")),
        last_signal=fields.get("last terminating signal"),
        pid=_leading_number(fields.get("pid")),
        runs=_leading_number(fields.get("runs")),
    )


class LwcrKey(enum.Enum):
    """What a loaded agent's LWCR (launch constraint) keys on; a cdhash dies with its binary."""

    NONE = "none"  # no LWCR block in the print
    CDHASH = "cdhash"  # the reqs hold "cdhash", which wins over anything else
    SIGNING_IDENTITY = "signing-identity"  # "signing-identifier" and "team-identifier"
    OTHER = "other"  # any other reqs, none, or a block the print never closes


#: The status reason for an agent launchd_agent's ``lwcr_needs_attention`` flags.
LWCR_CDHASH_REASON: Final[str] = (
    "launchd keys this agent's LWCR on its program's cdhash, so the next "
    "interpreter upgrade kills its next launch"
)
#: The first top-level LWCR block, to the next line ``\t}`` or, never closed, to the end.
_LWCR: Final = re.compile(r"^\tLWCR = \{$(?P<body>.*?)(?P<end>^\t\}$|\Z)", re.M | re.S)
#: Inside it, the ``reqs`` dictionary up to ``\t\t}``, each key three tabs deep in it, and
#: each key at any depth in it, an operator's nested requirements included.
_REQS: Final = re.compile(r'^\t\t"reqs" => \{$(?P<body>.*?)^\t\t\}$', re.M | re.S)
_REQ_KEY: Final = re.compile(r'^\t\t\t"(?P<key>[^"]+)" =>', re.M)
_NESTED_KEY: Final = re.compile(r'^\t{3,}"(?P<key>[^"]+)" =>', re.M)
_SIGNING_KEYS: Final = frozenset({"signing-identifier", "team-identifier"})
#: The operator under which every nested requirement must hold, so a cdhash there binds.
_ALL_OF: Final = "$and"
#: Operators under which a nested cdhash need not hold: another branch, or its inverse.
_NOT_BINDING: Final = frozenset({"$or", "$not"})


def lwcr_key(stdout: str) -> LwcrKey:
    """Which requirement the first LWCR block in *stdout*, a loaded agent's print, keys on.

    A cdhash binds three tabs deep in ``reqs``, or nested deeper under an ``$and`` with no
    ``$or`` or ``$not`` anywhere in ``reqs``: those could let the agent run without it.
    """
    block = _LWCR.search(stdout)
    if block is None:
        return LwcrKey.NONE
    if not block.group("end"):
        return LwcrKey.OTHER
    reqs = _REQS.search(block.group("body"))
    body = reqs.group("body") if reqs else ""
    keys = frozenset(_REQ_KEY.findall(body))
    if LwcrKey.CDHASH.value in keys or _binds_nested_cdhash(body):
        return LwcrKey.CDHASH
    return LwcrKey.SIGNING_IDENTITY if _SIGNING_KEYS <= keys else LwcrKey.OTHER


def _binds_nested_cdhash(reqs_body: str) -> bool:
    """Whether a cdhash nested in *reqs_body* must hold: under an ``$and``, never an or/not."""
    nested = frozenset(_NESTED_KEY.findall(reqs_body))
    return (
        LwcrKey.CDHASH.value in nested
        and _ALL_OF in nested
        and not nested & _NOT_BINDING
    )


# fuzz-target: the override listing, an undocumented launchctl format
def parse_disabled(text: str) -> dict[str, bool]:
    """Each label ``launchctl print-disabled`` lists, mapped to whether it is disabled.

    launchd has printed both ``=> disabled`` and ``=> true`` across macOS releases, so both
    spellings are read; an unrecognized word is skipped rather than guessed.
    """
    found: dict[str, bool] = {}
    for line in text.splitlines():
        entry = _DISABLED_ENTRY.match(line)
        if entry and entry["value"] in _DISABLED_WORDS:
            found[entry["label"]] = _DISABLED_WORDS[entry["value"]]
    return found


def disabled_entry_value(text: str, label: str) -> str | None:
    """The raw token ``launchctl print-disabled`` printed for *label*, or None if absent."""
    found: str | None = None
    for line in text.splitlines():
        entry = _DISABLED_ENTRY.match(line)
        if entry and entry["label"] == label:
            found = entry["value"]
    return found


def parse_daily_at(text: str) -> dict[str, int]:
    """A ``"HH:MM"`` config value as a ``StartCalendarInterval`` dict.

    Raises ValueError for anything but two-digit hours 00 to 23 and minutes 00 to 59.
    """
    found = _DAILY_AT.match(text)
    if found is None:
        raise ValueError(f"daily_at must be HH:MM on a 24-hour clock, not {text!r}")
    return {"Hour": int(found["hour"]), "Minute": int(found["minute"])}

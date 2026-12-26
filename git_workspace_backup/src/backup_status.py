"""Judge a destination's health for ``--mode status``.

Exit 2 means it cannot be judged: the agent is not installed, or no run record for the
destination can be read. Exit 1 lists every problem found, then late reads and notes, each
under a heading of its own, so a reader can tell them from the problems. Exit 75 means only
that a read of its own ran out of time; exit 0 is healthy, with notes. The verdict is a pure function of :class:`StatusFacts`, and a value it does not
recognize (an agent state, a run outcome, an upload summary) is a problem, never health.

The upload grace exists because the scheduled run is followed by an upload that can
legitimately lag; past it, "written but not uploaded" is a failure, which catches a signed-out
account or a paused sync, where the local folder exists and nothing leaves the machine. Both
thresholds are measured from the moment a snapshot's name records, when its run started. That
is earlier than its promotion by the length of the build, so each fires that much sooner, never
later.

``now`` must be naive local time, as snapshot names are; an aware one is refused where the
facts are gathered and where they are built, rather than escaping later as a comparison error.
A snapshot dated after ``now`` is a problem: its age is negative, so it would never go stale
and a pending upload would sit inside its grace for ever. That is a clock set back, or a
snapshot from the future, and either one must be said.

A skipped last run, an ``--if-due`` run on a day already covered, is not itself a problem,
and a run that finds the lock held records nothing. The destination is judged by what it holds:
the newest complete snapshot's age, manifest and upload, and the ledger, so a skip masks no
staleness. Nor does it mask an incomplete snapshot:
a skip overwrites the record of the run before it, so when the newest snapshot the ledger
holds is incomplete, that is reported in the record's place.

A last run whose only problems are sources that vanished while it read them (backup_zip) is
complete, so healthy; how many vanished is one note.

A bare-named folder under the destination that the ledger does not hold is a note, not a
problem. Prune never touches one, which is the safe direction, but one is never reclaimed
either: a promote that could not confirm leaves one, and after a machine restore the ledger,
kept under the home directory rather than in the destination, starts empty, so every old
snapshot becomes one.

Names carry the machine that took them (backup_machine), and several machines may share one
destination. A folder named for another machine is that machine's to prune, so all of them
are one informational count. A bare name, from before machine identity, is untracked as
above. A folder named for this machine that its ledger lacks is untracked too, and also a
problem, with two causes and a fix for each. Most likely it is this machine's own snapshot
that a run could not ledger (a promote that could not confirm, a ledger save that failed,
or a restore of this machine that started with an empty ledger), and it is checked and kept
or deleted by hand. Relabeling this machine would only make it worse: those folders would
then count as another machine's, which no machine prunes. Only a second machine using the
same label is fixed in the identity file, on one of them.

The newest manifest is believed only when it hashes to the ledger's value, the proof prune
also requires. The snapshot's name and that hash come from one ledger entry, selected once.
A manifest that does not match is reported unreadable, and the upload check then covers the
manifest file alone rather than a file list nothing vouches for.

"Not in iCloud" means two different things. A destination deliberately chosen elsewhere, on a
local or external disk, gets a note, and the upload check does not apply. A destination at
or under iCloud Drive's folder whose files are not in iCloud is a problem: iCloud Drive is
turned off or signed out, the folder is a plain local directory again, and every run succeeds
while nothing leaves the machine. Which one applies is decided against the injected home's
iCloud Drive folder, as backup_config names and resolves it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypeVar

import stdio_utf8

from backup_fs import ReadTimedOut, call_bounded, sha256_bytes
from backup_icloud import (
    UPLOAD_NONE,
    UPLOAD_NOT_ICLOUD,
    UPLOAD_PENDING,
    UPLOAD_TIMED_OUT,
    UPLOAD_UPLOADED,
    in_icloud_drive,
    read_upload,
)
from backup_ledger import (
    LAST_RUN_NAME,
    LedgerError,
    load_ledger,
    newest_complete_entry,
    read_last_run,
)
from backup_manifest import MANIFEST_NAME, parse_manifest
from backup_model import (
    OUTCOME_COMPLETE,
    OUTCOME_SKIPPED,
    STATE_PROMOTED,
    Ledger,
    LedgerEntry,
    Manifest,
    RunRecord,
)
from backup_proc import RunCmd
from backup_status_time import READ_AGENT, READ_MANIFEST, READ_UPLOAD
from backup_untracked import untracked_snapshots
from backup_machine import IDENTITY_SHOWN
from backup_promote import (
    MANIFEST_READ_TIMEOUT_S,
    ReadBoundedFn,
    read_manifest_or_late,
    parse_snapshot_name,
    split_snapshot_name,
)

AGENT_LOADED = "loaded"
AGENT_ABSENT = "absent"
AGENT_UNKNOWN = "unknown"
AGENT_TIMED_OUT = "timed out"
STALE_AFTER = timedelta(hours=36)
UPLOAD_GRACE = timedelta(hours=24)
EXIT_HEALTHY = 0
EXIT_ATTENTION = 1
EXIT_UNJUDGED = 2
#: launchd_agent's EXIT_TIMED_OUT, restated because this module imports no shared library.
EXIT_TIMED_OUT = 75
#: Prune keeps ``keep`` complete and at most ``keep`` incomplete snapshots, so a ledger
#: holding more than this many times ``keep`` means pruning is not keeping up.
MAX_SNAPSHOTS_PER_KEEP = 2
#: How long the destination may take to list, in seconds. It is listed for a note alone, so an
#: iCloud Drive that never answers costs that note, not the failures already read. The wait
#: comes out of the manifest's share of status's budget (backup_status_time).
LISTING_LIMIT_S = 5.0
#: How many untracked snapshot folders the note names before it counts the rest.
UNTRACKED_NAMED = 5
_HOUR = timedelta(hours=1)
_NO_TIME = timedelta(0)
#: Last-run outcomes that are not a problem by themselves.
_UNREMARKABLE_OUTCOMES = frozenset({OUTCOME_COMPLETE, OUTCOME_SKIPPED})
#: Upload summaries a verdict can act on; any other value is an unreadable upload state.
_KNOWN_UPLOADS = frozenset(
    {UPLOAD_UPLOADED, UPLOAD_PENDING, UPLOAD_NOT_ICLOUD, UPLOAD_TIMED_OUT}
)
_LATE_MANIFEST = "the newest snapshot's manifest (its files' upload was not checked)"
_ICLOUD_DRIVE_OFF = (
    "the destination is in iCloud Drive, yet its files are not in iCloud: check that iCloud "
    "Drive is signed in and turned on"
)
_NO_RUN_RECORD = (
    "no run record for this destination can be read: it has never run, or its "
    f"{LAST_RUN_NAME} is not this tool's"
)

_Read = TypeVar("_Read")


class StateReadError(LedgerError):
    """A recorded state file exists but cannot be read: like a foreign ledger, nothing to judge."""


def _require_naive(now: datetime) -> None:
    """Refuse an aware *now*: snapshot names record naive local time."""
    if now.tzinfo is not None:
        raise ValueError(
            f"now must be naive local time, as snapshot names are; got tzinfo {now.tzinfo!r}"
        )


@dataclass(frozen=True)
class StatusFacts:
    """Everything the verdict is a function of."""

    agent: str
    last_run: "RunRecord | None"
    ledger: Ledger
    keep: int
    newest_complete: "str | None"
    newest_manifest: "Manifest | None"
    upload: str
    now: datetime
    #: Whether the destination is iCloud Drive's folder or lies beneath it.
    in_icloud_drive: bool
    #: Snapshot-named folders directly under the destination that the ledger does not hold:
    #: bare ones, and ones named for this machine.
    untracked: tuple[str, ...] = ()
    #: This machine's identity, which the names it writes end in; None when not known.
    machine: "str | None" = None
    #: How many snapshot folders directly under the destination are named for other machines.
    other_machines: int = 0
    #: Problems the installed agent itself raises: a pinned destination not the one judged,
    #: and launchd_agent's LWCR_CDHASH_REASON when launchd keys the agent's LWCR on a cdhash.
    agent_problems: tuple[str, ...] = ()
    #: Whether the newest manifest is None only because its read ran out of time.
    manifest_timed_out: bool = False
    #: Whether git was too slow to name the checkout, so its files did (backup_checkout).
    checkout_timed_out: bool = False
    #: The late reads, by backup_status_time's names, that no time was left to start.
    unchecked: "frozenset[str]" = frozenset()
    #: Whether the destination was not listed in time, so nothing above says what is in it.
    unlisted: bool = False

    def __post_init__(self) -> None:
        """Refuse an aware ``now``, so no judgment ever compares it with a snapshot time."""
        _require_naive(self.now)


class _Listing(NamedTuple):
    """What the destination's listing says, in StatusFacts' field order after in_icloud_drive."""

    untracked: tuple[str, ...]
    machine: str
    other_machines: int


@dataclass(frozen=True)
class Verdict:
    """The exit code and the lines to print."""

    code: int
    lines: tuple[str, ...]


def gather_facts(
    *,
    destination: Path,
    state: Path,
    keep: int,
    agent: str,
    now: datetime,
    home: Path,
    run: RunCmd,
    machine: str,
    read_bounded: ReadBoundedFn = read_manifest_or_late,
) -> StatusFacts:
    """Read the ledger, the last run, and the newest complete snapshot's manifest and uploads.

    Raises ValueError, before reading anything, for an aware *now*. Raises LedgerError for a
    ledger this tool did not write, and StateReadError (a LedgerError) for a ledger or run
    record that exists but cannot be read. A manifest that is not read within
    MANIFEST_READ_TIMEOUT_S (``manifest_timed_out``), does not hash to the ledger, or does not
    parse is None. *home* is the home the configuration expands ``~`` against, so where iCloud
    Drive's folder is found. *machine* is this machine's identity, which tells its snapshot
    folders from other machines'.
    """
    _require_naive(now)
    in_drive = in_icloud_drive(destination, home)
    ledger = _read_state(state, load_ledger)
    last_run = _read_state(state, read_last_run)
    listed_folders = call_bounded(
        lambda: untracked_snapshots(destination, ledger, machine), LISTING_LIMIT_S
    )
    unlisted = listed_folders is None
    untracked, others = listed_folders or ((), 0)
    listing = _Listing(untracked, machine, others)
    newest = newest_complete_entry(ledger)
    if newest is None:
        return StatusFacts(
            agent,
            last_run,
            ledger,
            keep,
            None,
            None,
            UPLOAD_NONE,
            now,
            in_drive,
            *listing,
            unlisted=unlisted,
        )
    folder = destination / newest.name
    late, manifest = False, None
    try:
        manifest = _trusted_manifest(
            folder / MANIFEST_NAME, newest.manifest_sha256, read_bounded
        )
    except ReadTimedOut:
        late = True
    listed = manifest.files if manifest is not None else ()
    paths = [folder / MANIFEST_NAME, *(folder / item.name for item in listed)]
    upload = read_upload(paths, run=run)
    return StatusFacts(
        agent,
        last_run,
        ledger,
        keep,
        newest.name,
        manifest,
        upload,
        now,
        in_drive,
        *listing,
        manifest_timed_out=late,
        unlisted=unlisted,
    )


def judge(facts: StatusFacts) -> Verdict:
    """The verdict for *facts*: unjudged, problems, only late reads, or healthy; then notes."""
    if facts.agent == AGENT_ABSENT:
        # No plist, so no pin to compare: agent_problems is always empty here.
        return Verdict(EXIT_UNJUDGED, ("the launchd agent is not installed",))
    if facts.last_run is None:
        # The agent writing elsewhere is the likeliest reason this one has no record.
        return Verdict(EXIT_UNJUDGED, (_NO_RUN_RECORD, *facts.agent_problems))
    problems = (
        *facts.agent_problems,
        *_run_problems(facts, facts.last_run),
        *_ledger_problems(facts),
        *_snapshot_problems(facts),
        *_identity_problems(facts),
    )
    late = tuple(_late_reads(facts))
    notes = tuple(_notes(facts, facts.last_run))
    if problems:
        apart = (*_titled("Ran out of time", late), *_titled("Notes", notes))
        return Verdict(EXIT_ATTENTION, problems + apart)
    if late:
        return Verdict(EXIT_TIMED_OUT, late + notes)
    healthy = f"healthy: newest complete snapshot {facts.newest_complete}"
    return Verdict(EXIT_HEALTHY, (healthy, *notes))


def _titled(title: str, lines: tuple[str, ...]) -> tuple[str, ...]:
    """*lines* under a heading, which ``agent_status`` reads as "no reason"; none for none."""
    return (f"{title}:", *lines) if lines else ()


def _late_reads(facts: StatusFacts) -> Iterator[str]:
    """Each read that ran out of time, or never got any: no answer, good or bad."""
    uploads = "the newest snapshot's upload state"
    reads = (
        # First of the reads, so it always had time to start.
        (None, "git's answer about the checkout", facts.checkout_timed_out),
        (READ_AGENT, "the launchd agent's state", facts.agent == AGENT_TIMED_OUT),
        (READ_MANIFEST, _LATE_MANIFEST, facts.manifest_timed_out),
        (READ_UPLOAD, uploads, facts.upload == UPLOAD_TIMED_OUT),
    )
    for name, what, late in reads:
        if late:
            never = name in facts.unchecked
            why = "checked: the time ran out first" if never else "read in time"
            yield f"{what} was not {why}"


def _read_state(state: Path, reader: Callable[[Path], _Read]) -> _Read:
    """*reader* applied to *state*, with an OSError raised as StateReadError."""
    try:
        return reader(state)
    except OSError as exc:
        detail = f"could not read the recorded state under {state}: {exc}"
        raise StateReadError(detail) from exc


def _trusted_manifest(
    path: Path, expected_sha256: str, read_bounded: ReadBoundedFn
) -> "Manifest | None":
    """The manifest at *path* when it is read in time and hashes to *expected_sha256*."""
    data = read_bounded(path, MANIFEST_READ_TIMEOUT_S)
    if data is None or sha256_bytes(data) != expected_sha256:
        return None
    return parse_manifest(data)


def _promoted(ledger: Ledger) -> list[LedgerEntry]:
    """The ledger's snapshots: promoted entries, never an incoming copy's leftover."""
    return [entry for entry in ledger.entries if entry.state == STATE_PROMOTED]


def _age(name: "str | None", now: datetime) -> "timedelta | None":
    """How long before *now* snapshot *name* was taken; None when it names no moment."""
    taken = parse_snapshot_name(name) if name is not None else None
    return now - taken if taken is not None else None


def _whole_hours(span: timedelta) -> int:
    """*span* in whole hours, rounded down."""
    return span // _HOUR


def _run_problems(facts: StatusFacts, last: RunRecord) -> Iterator[str]:
    """What the agent's state and the last run record say is wrong."""
    if facts.agent not in (AGENT_LOADED, AGENT_TIMED_OUT):
        yield f"the launchd agent's state could not be read ({facts.agent})"
    if last.outcome not in _UNREMARKABLE_OUTCOMES:
        # When it finished names the run: the next one to fail alike is another failure.
        detail = stdio_utf8.spell_unsafe(last.detail)
        yield f"last run {last.outcome}, finished {last.finished}: {detail}"
    elif last.outcome == OUTCOME_SKIPPED:
        promoted = _promoted(facts.ledger)
        newest = max(promoted, key=lambda entry: entry.name) if promoted else None
        if newest is not None and not newest.complete:
            yield (
                f"the newest snapshot, {newest.name}, is incomplete "
                "(the last run was skipped, so its record is gone)"
            )


def _ledger_problems(facts: StatusFacts) -> Iterator[str]:
    """Whether the ledger holds more snapshots than pruning should ever leave."""
    held = len(_promoted(facts.ledger))
    if held > MAX_SNAPSHOTS_PER_KEEP * facts.keep:
        yield (
            f"the ledger holds {held} snapshots, more than {MAX_SNAPSHOTS_PER_KEEP} "
            f"times keep ({facts.keep})"
        )


def _snapshot_problems(facts: StatusFacts) -> Iterator[str]:
    """What is wrong with the newest complete snapshot: absent, misdated, stale or unread."""
    name = facts.newest_complete
    if name is None:
        yield "no complete snapshot exists"
        return
    age = _age(name, facts.now)
    if age is None:
        yield f"the newest complete snapshot's name records no time: {name}"
        return
    if age < _NO_TIME:
        yield (
            f"the newest complete snapshot, {name}, is dated after now: the clock has been "
            "set back, or the snapshot is from the future"
        )
    if age >= STALE_AFTER:
        yield f"the newest complete snapshot, {name}, is {_whole_hours(age)} h old"
    manifest = facts.newest_manifest
    if manifest is None and not facts.manifest_timed_out:
        yield (
            "the newest snapshot's manifest could not be read, or does not hash to "
            "the ledger"
        )
    elif manifest is not None and manifest.unclassified_ignored:
        paths = ", ".join(
            stdio_utf8.spell_unsafe(p) for p in manifest.unclassified_ignored
        )
        yield f"unclassified ignored paths (add each to extras or regenerable): {paths}"
    if facts.upload not in _KNOWN_UPLOADS:
        yield f"the newest snapshot's upload state could not be read ({facts.upload})"
    elif facts.upload == UPLOAD_NOT_ICLOUD and facts.in_icloud_drive:
        yield _ICLOUD_DRIVE_OFF
    elif facts.upload == UPLOAD_PENDING and age >= UPLOAD_GRACE:
        hours = _whole_hours(age)
        yield f"the newest snapshot is still not uploaded {hours} h after it was taken"


def _identity_problems(facts: StatusFacts) -> Iterator[str]:
    """Untracked folders named for this machine: its own unledgered, or a shared label."""
    named = [name for name in facts.untracked if _named_for(name, facts.machine)]
    if named:
        yield (
            f"snapshot folders named for this machine ({facts.machine}) are not in its "
            f"ledger: {listed_names(named)}. Each is most likely this machine's own snapshot "
            "that a run could not ledger (a failed promote confirm or ledger save, or a "
            "restore that started with an empty ledger): check it, and keep or delete it "
            "by hand. Only if a second machine uses the same label, edit "
            f"{IDENTITY_SHOWN} on one of them"
        )


def _named_for(name: str, machine: "str | None") -> bool:
    """Whether snapshot folder *name* carries *machine*'s label; never for None."""
    parts = split_snapshot_name(name)
    return machine is not None and parts is not None and parts.machine == machine


def listed_names(names: "Sequence[str]") -> str:
    """The first UNTRACKED_NAMED of *names*, then a count of the rest.

    The run line names its vanished sources the same way, so it stays one line however many.
    """
    rest = len(names) - UNTRACKED_NAMED
    more = f" and {rest} more" if rest > 0 else ""
    return ", ".join(stdio_utf8.spell_unsafe(n) for n in names[:UNTRACKED_NAMED]) + more


def _notes(facts: StatusFacts, last: RunRecord) -> Iterator[str]:
    """What is worth saying that is not a problem, the last run's vanished sources included."""
    if last.vanished:
        count = len(last.vanished)
        noun, label = ("item", "a failure") if count == 1 else ("items", "failures")
        yield f"{count} {noun} vanished during the last run (not {label})"
    age = _age(facts.newest_complete, facts.now)
    pending = facts.upload == UPLOAD_PENDING
    # A snapshot dated after now is already a problem, never a pending upload inside its grace.
    if pending and age is not None and _NO_TIME <= age < UPLOAD_GRACE:
        yield f"upload pending, inside its {_whole_hours(UPLOAD_GRACE)} h grace"
    if facts.upload == UPLOAD_NOT_ICLOUD and not facts.in_icloud_drive:
        yield "the destination is not in iCloud Drive; the upload check does not apply"
    if facts.unlisted:
        yield "the destination was not listed in time, so untracked folders were not looked for"
    if facts.untracked:
        yield (
            "the ledger does not track these snapshot folders, so this tool never prunes "
            f"them: {listed_names(facts.untracked)}"
        )
    if facts.other_machines:
        count = facts.other_machines
        whose = (
            "snapshot from another machine"
            if count == 1
            else "snapshots from other machines"
        )
        yield (
            f"{count} {whose} share this destination; each is pruned by the machine "
            "that took it, never by this one"
        )

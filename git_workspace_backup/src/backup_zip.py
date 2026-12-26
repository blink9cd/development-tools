"""Write the whitelisted files into extras.zip under workspace/, claude/ and home/ prefixes.

Include-only: nothing enters the archive unless a
configured entry names it. Every entry must match at least one regular file: an entry
that silently matches nothing is how a backup quietly stops covering something.

An entry means what it means to drift detection. Its root is walked, and a regular file is
covered when ``backup_drift.pattern_matches`` accepts its path, so a matched directory brings
everything beneath it. The walk never descends where ``pattern_reaches_beneath`` says no
match can lie, so an entry naming one dotfile in a home root lists that root and nothing
else. Drift judges "backed up" by the same rules, so the archive holds exactly the files
drift calls covered, less those recorded as skipped or failed. A directory the walk cannot
list is a failed item and the walk goes on: nothing beneath it vanishes unrecorded.

A source that disappears while the run reads it is recorded as vanished, not failed. A tool
that cleans up its own temporary files can delete a file between the walk listing it and the
archive reading it, or delete the folder the walk was about to list. So when a member read
or a listing below the root fails, ``backup_vanish`` judges the path: provably gone beneath
the same root the walk started in means it vanished, and it is listed in ``vanished``, which
never makes a snapshot incomplete. Anything else, a path still present that cannot be read, a
read that outlived its bound, a path not provably gone, or a root removed or replaced after
the walk, stays a failed item. The root is never vanished: a configured root that is missing
was never there to lose. An entry whose every match vanished is a failed item too, so an
entry cannot stop covering anything without a word.

Nothing beneath a root is followed; the root itself is configuration, and may be a link. A
symlink the pattern reaches (one it matches, or a directory link on the way to a match)
is recorded and skipped, and a special file (a FIFO, a socket) is skipped. A member is read
through ``backup_fs.read_regular_file``: relative to a descriptor on its root, opened with
``O_NOFOLLOW_ANY`` so that no component beneath the root may be a symlink, opened without
waiting on a FIFO, and refused unless its fstat says regular file; here a watchdog bounds
it. So a path swapped after the walk (its last component or any directory above it, up to
the root) can neither leave the root nor hang the run. The member's time and mode
come from that same fstat.

The gap that remains: ``O_NOFOLLOW_ANY`` is macOS's, and an interpreter that does not
expose it falls back to ``O_NOFOLLOW``, which guards only the last component. There, a
directory swapped for a symlink between the walk and the read is followed.

Every member name is checked with the manifest's own safe-name rule before anything is
written, because ``ZipInfo`` silently rewrites a name such as ``home/.`` to ``home`` and
``/x`` to ``x``: the archive would then hold a name the manifest does not, and the manifest
would record one its own parser refuses, so the snapshot would read as not this tool's. So a
prefix must be one safe component, and a pattern that could name a path outside its root is
a failed item.
"""

from __future__ import annotations

import errno
import os
import tempfile
import threading
import time
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from operator import attrgetter
from pathlib import Path

from backup_drift import pattern_matches, pattern_reaches_beneath
from backup_fs import (
    STREAM_CHUNK_BYTES,
    ReadTimedOut,
    call_or_late,
    read_regular_file as read_regular_file,
    stream_regular_file,
)
from backup_json import apfs_name_key, is_safe_relative_name
from backup_model import FailedItem, FileEntry
from backup_vanish import (
    ROOT_CHANGED_REASON,
    Absence,
    RootIdentity,
    judge_absence,
    root_identity,
)

#: Bound on reading one member. Whitelisted files are small config that reads in
#: milliseconds; the bound is for the one that is not local (an iCloud-offloaded file
#: downloads on first read), so a stuck read costs one failed item instead of holding the
#: run lock into launchd's next firing.
MEMBER_READ_TIMEOUT_S = 60.0
#: The failure reason for a member read that failed or outlived its bound: the bounded
#: reader reports both as the same None.
UNREADABLE_MEMBER = "unreadable or timed out"
_UNREADABLE_DIRECTORY = "unreadable directory: "
#: The failure reason for an entry that matched files at the walk and archived none of them,
#: because every one vanished before its read: the entry covered nothing this run.
EVERY_MATCH_VANISHED = "every match vanished during the run"
#: The failure reason for an entry whose only matches are excluded. The one file a run
#: excludes is the machine identity file (backup_build), so the reason names it.
ONLY_EXCLUDED = "matched only the machine identity file, which never travels"
#: The zip format's first and last representable member times.
_ZIP_FIRST_TIME = (1980, 1, 1, 0, 0, 0)
_ZIP_LAST_TIME = (2107, 12, 31, 23, 59, 59)
#: A zip member keeps the Unix mode in the high 16 bits of its external attributes.
_MODE_MASK = 0xFFFF
_EXTERNAL_ATTR_MODE_SHIFT = 16
#: Maximum RAM buffered per member before spilling to temporary disk storage.
_SPOOL_LIMIT_BYTES = 1 << 20
#: Worst-case deflate expansion: one 5-byte stored-block header per 65,535-byte block.
_DEFLATE_BLOCK_MAX = 65535
_DEFLATE_BLOCK_OVERHEAD = 5


@dataclass(frozen=True)
class StreamedMember:
    """One member streamed into a bounded spool, with its fstat, sha256, and byte size."""

    spool: tempfile.SpooledTemporaryFile[bytes]
    status: os.stat_result
    sha256: str
    size: int


class PatternError(ValueError):
    """A whitelist pattern that could name a path outside its root."""


@dataclass(frozen=True)
class ZipSource:
    """One root and the whitelist entries matched under it; *prefix* is one component.

    *excluded* names root-relative files never archived, whatever entry matches them; each
    is compared ignoring case, as APFS compares names. A run excludes only the machine
    identity file, which is what an entry matching nothing else is told it matched.
    """

    prefix: str
    root: Path
    patterns: tuple[str, ...]
    excluded: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ZipResult:
    """What entered the archive, what failed, which symlinks were skipped, and what vanished.

    *vanished* names, as archive member names, each file or folder that disappeared while the
    run read it.
    """

    members: tuple[FileEntry, ...]
    failed: tuple[FailedItem, ...]
    skipped_symlinks: tuple[str, ...]
    vanished: tuple[str, ...] = ()


@dataclass(frozen=True)
class Expansion:
    """What walking a root for one pattern found, as root-relative POSIX names.

    *files* are the regular files the pattern covers and *symlinks* the links it reaches,
    both sorted component by component. *unreadable_dirs* pairs each directory the walk
    could not list with why; ``""`` names the root itself. *vanished_dirs* are the
    directories below the root that were gone by the time the walk listed them. *root* is
    the root's identity when the walk started, None when it was not a folder then: a later
    read failure may count as vanished only beneath that same folder.
    """

    files: tuple[str, ...]
    symlinks: tuple[str, ...]
    unreadable_dirs: tuple[tuple[str, str], ...]
    vanished_dirs: tuple[str, ...] = ()
    root: "RootIdentity | None" = None


def expand(root: Path, pattern: str) -> Expansion:
    """Walk *root* for *pattern* by drift's matching rules, following nothing.

    PatternError for a pattern that could name a path outside *root*. The tree itself never
    raises: a directory that cannot be listed is reported in ``unreadable_dirs``.
    """
    if not is_safe_relative_name(pattern):
        raise PatternError(
            f"unsafe pattern, it could name a path outside its root: {pattern!r}"
        )
    walk = _PatternWalk(root, pattern)
    pending = [""]
    while pending:
        # A stack fed in reverse visits the subdirectories in sorted order.
        pending.extend(reversed(walk.visit(pending.pop())))
    return walk.expansion()


def write_zip(out: Path, sources: Sequence[ZipSource]) -> ZipResult:
    """Archive every whitelisted file of *sources* into *out*.

    ValueError, before anything is created, when a source's prefix is not one safe path
    component.
    """
    for source in sources:
        _require_single_component(source.prefix)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        writer = _ArchiveWriter(archive, spool_dir=out.parent)
        for source in sources:
            for pattern in source.patterns:
                writer.add_pattern(source, pattern)
    return ZipResult(
        tuple(writer.members),
        tuple(writer.failed),
        tuple(sorted(writer.skipped)),
        tuple(writer.vanished),
    )


def read_member(
    root: Path,
    rel: str,
    timeout: float,
    *,
    spool_dir: "Path | None" = None,
) -> "StreamedMember | None":
    """Stream :func:`stream_regular_file` into a bounded spool on a watchdog; None on error.

    *spool_dir* sets where a rolled-over spool lives (the private staging folder during a
    backup run; None leaves the choice to ``tempfile`` for direct callers). On timeout the
    worker is canceled between chunks and any spool it opened is closed.
    """
    cancel = threading.Event()
    lock = threading.Lock()
    handed_off: list[tempfile.SpooledTemporaryFile[bytes]] = []

    def _stream() -> StreamedMember:
        spool_path = str(spool_dir) if spool_dir is not None else None
        spool: tempfile.SpooledTemporaryFile[bytes] = tempfile.SpooledTemporaryFile(
            max_size=_SPOOL_LIMIT_BYTES, dir=spool_path
        )
        try:
            status, digest, size = stream_regular_file(root, rel, spool, cancel=cancel)
            spool.seek(0)
            with lock:
                if cancel.is_set():
                    raise OSError(errno.ECANCELED, f"read canceled: {rel}")
                handed_off.append(spool)
        except BaseException:
            spool.close()
            raise
        return StreamedMember(spool, status, digest, size)

    try:
        return call_or_late(_stream, timeout)
    except ReadTimedOut:
        with lock:
            cancel.set()
            for spool in handed_off:
                spool.close()
        return None


class _PatternWalk:
    """One root walked for one pattern, collecting what :func:`expand` reports."""

    def __init__(self, root: Path, pattern: str) -> None:
        self._root = root
        self._pattern = pattern
        # Taken before anything is listed, so every later judgment is held to this folder.
        self._identity = root_identity(root)
        self._files: list[str] = []
        self._symlinks: list[str] = []
        self._unreadable: list[tuple[str, str]] = []
        self._vanished: list[str] = []

    def visit(self, rel_dir: str) -> list[str]:
        """Classify one directory's entries; return its subdirectories worth descending."""
        subdirs: list[str] = []
        try:
            with os.scandir(self._root / rel_dir) as listing:
                entries = sorted(listing, key=attrgetter("name"))
            for entry in entries:
                rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                self._classify(entry, rel, subdirs)
        except OSError as exc:
            self._record_unlisted(rel_dir, exc.strerror or str(exc))
        return subdirs

    def _record_unlisted(self, rel_dir: str, reason: str) -> None:
        """File a folder the walk could not list as vanished or unreadable."""
        verdict = (
            judge_absence(self._root, rel_dir, self._identity)
            if rel_dir
            else Absence.PRESENT
        )
        if verdict is Absence.VANISHED:
            self._vanished.append(rel_dir)
        elif verdict is Absence.ROOT_CHANGED:
            self._unreadable.append((rel_dir, ROOT_CHANGED_REASON))
        else:
            self._unreadable.append((rel_dir, reason))

    def expansion(self) -> Expansion:
        """What the walk found."""
        return Expansion(
            _by_component(self._files),
            _by_component(self._symlinks),
            tuple(self._unreadable),
            tuple(self._vanished),
            self._identity,
        )

    def _classify(self, entry: os.DirEntry[str], rel: str, subdirs: list[str]) -> None:
        """File one entry as a covered file, a reached symlink, or a directory to descend."""
        if entry.is_symlink():
            if self._link_may_hide_a_match(entry, rel):
                self._symlinks.append(rel)
        elif entry.is_dir(follow_symlinks=False):
            if pattern_reaches_beneath(self._pattern, rel):
                subdirs.append(rel)
        elif entry.is_file(follow_symlinks=False) and pattern_matches(
            self._pattern, rel
        ):
            self._files.append(rel)

    def _link_may_hide_a_match(self, entry: os.DirEntry[str], rel: str) -> bool:
        """Whether the link matches, or links to a directory a match could lie in."""
        if pattern_matches(self._pattern, rel):
            return True
        if not pattern_reaches_beneath(self._pattern, rel):
            return False
        # Only a directory can hold a path beneath the link. is_dir() stats the target to
        # learn its type; nothing behind the link is listed or read.
        try:
            return entry.is_dir()
        except OSError:
            return True  # its type cannot be read, so it may hide a match


class _ArchiveWriter:
    """Collects one archive's members, failures and skipped symlinks as it is written."""

    def __init__(
        self, archive: zipfile.ZipFile, *, spool_dir: "Path | None" = None
    ) -> None:
        self._archive = archive
        self._spool_dir = spool_dir
        self._written: set[str] = set()
        self._failed_directories: set[str] = set()
        self.members: list[FileEntry] = []
        self.failed: list[FailedItem] = []
        self.skipped: set[str] = set()
        self.vanished: list[str] = []

    def add_pattern(self, source: ZipSource, pattern: str) -> None:
        """Archive what *pattern* covers under *source*, recording each failure."""
        item = f"{source.prefix}:{pattern}"
        try:
            found = expand(source.root, pattern)
        except PatternError as exc:
            self.failed.append(FailedItem(item, str(exc)))
            return
        for rel_dir, reason in found.unreadable_dirs:
            self._fail_directory(source.prefix, rel_dir, reason)
        for rel_dir in found.vanished_dirs:
            self._record_vanished(f"{source.prefix}/{rel_dir}")
        self.skipped.update(
            name for _, name in self._safely_named(source, found.symlinks)
        )
        excluded = {apfs_name_key(name) for name in source.excluded}
        files = [rel for rel in found.files if apfs_name_key(rel) not in excluded]
        if not files:
            reason = ONLY_EXCLUDED if found.files else "matched no files"
            self.failed.append(FailedItem(item, reason))
            return
        vanished = [
            self._add_file(source.root, rel, name, found.root)
            for rel, name in self._safely_named(source, files)
        ]
        if vanished and all(vanished):
            self.failed.append(FailedItem(item, EVERY_MATCH_VANISHED))

    def _fail_directory(self, prefix: str, rel_dir: str, reason: str) -> None:
        """Record an unlistable directory once, however many patterns reached it."""
        name = f"{prefix}/{rel_dir}" if rel_dir else prefix
        if name not in self._failed_directories:
            self._failed_directories.add(name)
            self.failed.append(FailedItem(name, f"{_UNREADABLE_DIRECTORY}{reason}"))

    def _record_vanished(self, name: str) -> None:
        """Record *name* as vanished once, however many patterns reached it."""
        if name not in self.vanished:
            self.vanished.append(name)

    def _safely_named(
        self, source: ZipSource, rels: Sequence[str]
    ) -> "list[tuple[str, str]]":
        """Each relative name with its member name; an unsafe one is a failure, left out."""
        named: list[tuple[str, str]] = []
        for rel in rels:
            name = f"{source.prefix}/{rel}"
            if is_safe_relative_name(name):
                named.append((rel, name))
            else:
                self.failed.append(FailedItem(name, "unsafe archive member name"))
        return named

    def _add_file(
        self, root: Path, rel: str, name: str, identity: "RootIdentity | None"
    ) -> bool:
        """Write *rel* under *root* as member *name*, once; whether it vanished instead.

        *identity* is the root's when the walk started.
        """
        if name in self._written:
            return False  # two entries named the same file
        read = read_member(root, rel, MEMBER_READ_TIMEOUT_S, spool_dir=self._spool_dir)
        if read is None:
            # Checked after the read, so a file deleted before or during it is told apart
            # from one still there that could not be read in time.
            return self._file_unread(root, rel, name, identity)
        try:
            info = _member_info(name, read.status)
            zip64 = _needs_zip64(read.size)
            # ZipFile.open("w") is binary-only and accepts no newline= parameter.
            with self._archive.open(  # reliability: ignore[RL004] ZipFile binary open
                info, "w", force_zip64=zip64
            ) as dest:
                for chunk in iter(lambda: read.spool.read(STREAM_CHUNK_BYTES), b""):
                    dest.write(chunk)
        finally:
            read.spool.close()
        self._written.add(name)
        self.members.append(FileEntry(name, read.sha256, read.size))
        return False

    def _file_unread(
        self, root: Path, rel: str, name: str, identity: "RootIdentity | None"
    ) -> bool:
        """Record a member whose read failed as vanished or failed; whether it vanished."""
        verdict = judge_absence(root, rel, identity)
        if verdict is Absence.VANISHED:
            self._record_vanished(name)
            return True
        reason = (
            ROOT_CHANGED_REASON
            if verdict is Absence.ROOT_CHANGED
            else UNREADABLE_MEMBER
        )
        self.failed.append(FailedItem(name, reason))
        return False


def _needs_zip64(size: int) -> bool:
    """Whether a deflated member of *size* raw bytes may exceed ``ZIP64_LIMIT``."""
    overhead = (size // _DEFLATE_BLOCK_MAX + 1) * _DEFLATE_BLOCK_OVERHEAD
    return size + overhead >= zipfile.ZIP64_LIMIT


def _member_info(name: str, status: os.stat_result) -> zipfile.ZipInfo:
    """A deflated member named *name*, its time and mode taken from *status*."""
    local = time.localtime(status.st_mtime)
    stamp = (
        local.tm_year,
        local.tm_mon,
        local.tm_mday,
        local.tm_hour,
        local.tm_min,
        local.tm_sec,
    )
    info = zipfile.ZipInfo(name, min(max(stamp, _ZIP_FIRST_TIME), _ZIP_LAST_TIME))
    info.external_attr = (status.st_mode & _MODE_MASK) << _EXTERNAL_ATTR_MODE_SHIFT
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _by_component(names: list[str]) -> tuple[str, ...]:
    """*names* sorted component by component, so a directory's contents stay together."""
    return tuple(sorted(names, key=lambda name: name.split("/")))


def _require_single_component(prefix: str) -> None:
    """ValueError unless *prefix* is one safe path component."""
    if "/" in prefix or not is_safe_relative_name(prefix):
        raise ValueError(
            f"a zip prefix must be one safe path component, not {prefix!r}"
        )

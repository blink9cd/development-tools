"""Judge whether a source the run failed to read is provably gone, or must stay a failure.

A source that disappears while the run reads it is recorded as vanished rather than failed
(backup_zip), so this judgment decides whether a lost file is reported. It is biased toward
failure: only a path provably absent, beneath the very root the walk started in, is vanished.

The root is held to its identity. When a pattern's walk starts, :func:`root_identity`
records the root's device and inode; a later check first opens the root (following a link
there, as the read does, since the root is configuration) and refuses unless it is still that
same directory. A root removed, or replaced by another folder, after the walk would otherwise
make every member look gone.

Beneath the root the check judges the tree the read opens: relative to a descriptor on the
root, one component at a time, following no link. A component that no longer exists, or a
folder on the way that is no longer a folder, means the path is gone. A link on the way (a
loop included), a permission error, or any other failure means it is not provably gone.

The check is a filesystem call on a path whose read just failed, possibly on a hung mount, so
it runs under the same watchdog the read does; a check that outlives its bound answers
present, and the source stays a failure.
"""

from __future__ import annotations

import enum
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from backup_fs import call_bounded
from backup_json import is_safe_relative_name

#: Bound on judging one path. A handful of stats on local folders takes microseconds; the
#: bound is for a mount that hangs, which costs one failed item rather than the run.
ABSENCE_CHECK_TIMEOUT_S = 10.0
#: The failure reason for a source whose root is gone or is no longer the folder walked.
ROOT_CHANGED_REASON = "source root changed or gone during the run"


class Absence(enum.Enum):
    """What a check concluded about a source the run could not read."""

    #: Provably gone beneath the unchanged root: recorded as vanished.
    VANISHED = "vanished"
    #: Present, or not provably gone: a failed item.
    PRESENT = "present"
    #: The root is gone or is another folder now: a failed item with its own reason.
    ROOT_CHANGED = "root changed"


@dataclass(frozen=True)
class RootIdentity:
    """The device and inode of the folder a pattern's walk started in."""

    device: int
    inode: int


def root_identity(root: Path) -> "RootIdentity | None":
    """*root*'s identity, following a link there; None unless it is a readable folder."""
    try:
        status = os.stat(root)
    except OSError:
        return None
    if not stat.S_ISDIR(status.st_mode):
        return None
    return RootIdentity(status.st_dev, status.st_ino)


def judge_absence(root: Path, rel: str, identity: "RootIdentity | None") -> Absence:
    """Whether *rel* under *root* is gone, judged under a bound; PRESENT if it outlives it.

    *identity* is what :func:`root_identity` recorded when the walk started; None (a root
    that was not a folder then) never lets anything vanish.
    """
    verdict = call_bounded(
        lambda: _judge_unbounded(root, rel, identity), ABSENCE_CHECK_TIMEOUT_S
    )
    return Absence.PRESENT if verdict is None else verdict


# dir_fd, O_DIRECTORY, and O_NOFOLLOW are POSIX-only; the split mirrors backup_fs's, which a
# win32 type check needs. The win32 arm exists only for that pass.
if sys.platform == "win32":

    def _judge_unbounded(
        root: Path, rel: str, identity: "RootIdentity | None"
    ) -> Absence:  # pragma: only-on win32
        """Nothing is provably gone where members cannot be read at all."""
        return Absence.PRESENT

else:  # pragma: only-on posix
    #: The root is configuration, so it alone is opened following a link.
    _OPEN_ROOT = os.O_RDONLY | os.O_DIRECTORY
    #: Each folder beneath it is opened refusing a link.
    _OPEN_BENEATH = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def _judge_unbounded(
        root: Path, rel: str, identity: "RootIdentity | None"
    ) -> Absence:
        """:func:`judge_absence` without its bound."""
        if identity is None:
            return Absence.ROOT_CHANGED
        if not is_safe_relative_name(rel):
            return Absence.PRESENT
        try:
            root_fd = os.open(root, _OPEN_ROOT)
        except OSError:
            return Absence.ROOT_CHANGED
        try:
            status = os.fstat(root_fd)
            if (status.st_dev, status.st_ino) != (identity.device, identity.inode):
                return Absence.ROOT_CHANGED
            return _judge_beneath(root_fd, rel.split("/"))
        finally:
            os.close(root_fd)

    def _judge_beneath(dir_fd: int, parts: list[str]) -> Absence:
        """Whether the path *parts* names beneath the folder *dir_fd* is gone."""
        name, rest = parts[0], parts[1:]
        try:
            status = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return Absence.VANISHED
        except OSError:
            return Absence.PRESENT
        if not rest:
            return Absence.PRESENT
        if stat.S_ISLNK(status.st_mode):
            return (
                Absence.PRESENT
            )  # the read refuses a link; what lies past it is unknown
        if not stat.S_ISDIR(status.st_mode):
            return Absence.VANISHED  # a folder on the way is no longer a folder
        try:
            child_fd = os.open(name, _OPEN_BENEATH, dir_fd=dir_fd)
        except FileNotFoundError:
            return Absence.VANISHED
        except OSError:
            return Absence.PRESENT
        try:
            return _judge_beneath(child_fd, rest)
        finally:
            os.close(child_fd)

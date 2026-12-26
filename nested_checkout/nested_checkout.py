#!/usr/bin/env python3
"""Answer "is this directory the top of another checkout?" from git's own ``.git`` marker.

Why this exists
---------------
Some tools keep linked worktrees inside the checkout they belong to; one such layout is
the example throughout this module, where a session tool keeps them all in one folder.
In that layout, session worktrees live inside the primary checkout
(``.claude/worktrees/<name>/``), each a full copy of the tree. A walker rooted at the
primary checkout that descends into one gates, counts, lints or (for a cleaner) deletes
another session's files as if they were its own. A walker that prunes every
dot-directory, or trusts ``.gitignore`` and git's answer, is safe only for that one
location. A name list or an ignore rule is a proxy; the authoritative signal is the
entry git itself uses to find a checkout's top, a ``.git`` directory (a clone) or a
``.git`` FILE (a linked worktree or a submodule). Keying on it holds wherever the
checkout sits and whether or not git can be asked.

The root exemption
------------------
A walk's own root is never tested: it is normally a checkout too, and a tool pointed AT
a worktree must walk that worktree. ``os.walk``'s ``dirnames`` prune judges only
children, so it exempts the root for free; :func:`is_under_nested_checkout` excludes it
explicitly. ``nested_checkout.md`` records the failure that inverting this produces.

Entry point assumptions
-----------------------
A library with no CLI. Both functions are pure queries: they read paths and write
nothing. A missing path reads as NOT a checkout, because ``os.lstat`` collapses
``FileNotFoundError`` and ``NotADirectoryError`` to ``False``; symlinks and other
non-regular ``.git`` entries are refused rather than followed, and a ``.git`` file must
start with a ``gitdir:`` pointer carrying a non-empty, NUL-free path.
"""

from __future__ import annotations

import errno
import os
import stat
from itertools import takewhile
from pathlib import Path

#: The entry marking a directory as the top of a checkout: a directory in a clone, a FILE
#: in a linked worktree or a submodule.
MARKER = ".git"
#: The system folders macOS keeps at the root of a mounted volume. Several are root-only,
#: so when a volume is mounted inside a checkout (a worktrees folder on its own volume,
#: say) a walk meets folders it may not look into. None is ever a checkout.
VOLUME_METADATA_DIRS = frozenset(
    {
        ".DocumentRevisions-V100",
        ".Spotlight-V100",
        ".TemporaryItems",
        ".Trashes",
        ".fseventsd",
    }
)
_GITDIR_PREFIX = b"gitdir:"
#: Bounded read cap for a ``.git`` pointer file's first line.
_MAX_GITDIR_BYTES = 4096


def _read_gitdir_head(marker: Path) -> bytes | None:
    """Open *marker* without following symlinks and read a bounded prefix, or None."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        descriptor = os.open(marker, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if exc.errno == getattr(errno, "ELOOP", -1):
            return None
        raise
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            return None
        return os.read(descriptor, _MAX_GITDIR_BYTES)
    finally:
        os.close(descriptor)


def _is_valid_gitdir_pointer(head: bytes) -> bool:
    """True when *head* starts with ``gitdir:`` followed by a non-empty, NUL-free path."""
    if not head.startswith(_GITDIR_PREFIX):
        return False
    first_line = head.splitlines()[0]
    if b"\x00" in first_line:
        return False
    return bool(first_line[len(_GITDIR_PREFIX) :].strip())


def is_nested_checkout(directory: Path) -> bool:
    """True when *directory* holds a real ``.git`` directory or ``gitdir:`` file.

    Call it on a walk's CHILDREN only, never on the walk's root (see the module
    docstring). Returns ``False``, rather than raising, for a missing path and for a
    :data:`VOLUME_METADATA_DIRS` folder that refuses the look; any other unreadable
    entry propagates rather than silently pruning or skipping.
    """
    marker = directory / MARKER
    try:
        info = os.lstat(marker)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except PermissionError:
        if directory.name in VOLUME_METADATA_DIRS:
            return False
        raise
    if stat.S_ISDIR(info.st_mode):
        return True
    if not stat.S_ISREG(info.st_mode):
        return False
    head = _read_gitdir_head(marker)
    return head is not None and _is_valid_gitdir_pointer(head)


def is_under_nested_checkout(path: Path, root: Path) -> bool:
    """True when a directory strictly below *root*, at or above *path*'s parent, is a checkout.

    The ancestor form of :func:`is_nested_checkout`, for walkers that glob first and
    filter after and so have no prune step. *root* itself is never tested, and a *path*
    not strictly below *root* is never in a nested checkout: nothing at or above *root*
    is ever examined, so the answer cannot depend on directories the caller never named.

    Membership is lexical (after normalizing ``..`` segments with ``os.path.normpath``):
    *path* and *root* must be spelled alike (both resolved, or both unresolved; both
    absolute, or both relative), otherwise the answer is False and the checkout is walked.
    A checkout's own top, passed as *path*, is not under one; a caller filtering directory
    hits rejects it with :func:`is_nested_checkout`.
    """
    norm_path = Path(os.path.normpath(path))
    norm_root = Path(os.path.normpath(root))
    if norm_root not in norm_path.parents:
        return False
    below_root = takewhile(lambda parent: parent != norm_root, norm_path.parents)
    return any(is_nested_checkout(parent) for parent in below_root)

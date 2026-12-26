"""The snapshot folders under a destination that this machine's ledger does not hold.

Status notes them, and never touches one: backup_status's docstring says whose each may be.
"""

from __future__ import annotations

import itertools
import os
from pathlib import Path

from backup_model import Ledger
from backup_promote import split_snapshot_name

#: How many destination entries are examined for untracked snapshot folders: a destination
#: grown huge costs a partial note, never an unbounded listing.
UNTRACKED_SCAN_LIMIT = 10_000


def untracked_snapshots(
    destination: Path, ledger: Ledger, machine: str
) -> "tuple[tuple[str, ...], int]":
    """The snapshot folders under *destination* that *ledger* lacks, by whose they are.

    The untracked ones, sorted: bare names and names carrying *machine*. Then how many carry
    another machine's label, which are that machine's to track. Judged by ``lstat`` alone,
    so a symlink is never a folder here and nothing is followed, and at most
    UNTRACKED_SCAN_LIMIT entries are examined. A destination that cannot be listed gives
    none: that is already a problem of its own, since the manifest and upload reads beneath
    it fail too, and a note would only say it twice.
    """
    tracked = {entry.name for entry in ledger.entries}
    found: list[str] = []
    others = 0
    try:
        with os.scandir(destination) as listing:
            for item in itertools.islice(listing, UNTRACKED_SCAN_LIMIT):
                parts = split_snapshot_name(item.name)
                if (
                    item.name in tracked
                    or parts is None
                    or not item.is_dir(follow_symlinks=False)
                ):
                    continue
                if parts.machine in (None, machine):
                    found.append(item.name)
                else:
                    others += 1
    except OSError:
        return (), 0
    return tuple(sorted(found)), others

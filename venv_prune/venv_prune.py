#!/usr/bin/env python3
"""Answer "is this directory a Python virtual environment?" from the PEP 405 marker.

Why this exists
---------------
In the repository it comes from, every discovery-based gate prunes a set of directory
NAMES it should never descend into: ``.git``, ``node_modules``, ``__pycache__``, the
tool caches, and ``.venv``. A name list only knows the names someone thought of. A
setup step that creates its virtualenv as ``.tools-venv`` at a project's root, which is
not ``.venv``, leaves a user who then points the gates at that root with thousands of
findings about third-party package code: unpaired modules, missing ``samples/`` dirs,
absolute paths in ``site-packages``. Nothing leaked and nothing is misconfigured; the
walk simply descended into a tree that was never ours to check.

Widening the name list would fix that one name and leave the class open, because the
name is a *proxy*. The authoritative signal is the one the runtime itself uses:
PEP 405 defines a virtual environment as a directory containing ``pyvenv.cfg``, and
CPython computes ``sys.prefix`` by finding exactly that file. Keying on the marker
makes the answer independent of what anyone named the directory, so a hand-made
``venv/``, a versioned ``.venv311/``, and a setup step's ``.tools-venv`` all prune for
the same reason.

This is additive to each tool's existing name set, not a replacement for it. A
half-built or partially-deleted venv whose ``pyvenv.cfg`` never got written still
should not be walked, and the name list is what catches that.

Why it does not parse the marker
--------------------------------
Presence is the contract. PEP 405 mandates no particular key, tools disagree about
what they write into it, and a stricter check could only ever produce false negatives
(a real venv the gate then walks). The file's *existence* is what the runtime keys
on, so it is what this keys on too.

Entry point assumptions
-----------------------
Called once per directory at a walk's prune step, alongside the caller's own name
check, on the directory itself rather than on its children, so a venv root is never
entered and nothing beneath it is ever visited. The function is a pure query: it
reads one path and writes nothing.

A path that cannot be examined (missing, permission-denied, or not a directory at
all) reads as *not* a virtualenv, which is the safe direction for a gate: the cost
of a wrong ``False`` is scanning a tree that turns out to be third-party, while the
cost of a wrong ``True`` is silently skipping real source and reporting a clean run
for code nobody checked. ``Path.is_file`` already collapses those OSError cases to
``False``, so the safe default is the default.
"""

from __future__ import annotations

import os
import stat
from itertools import takewhile
from pathlib import Path

# PEP 405's marker file. A directory holding one is a virtual environment root: this
# is the same file CPython looks for when it computes sys.prefix at startup.
_MARKER_NAME = "pyvenv.cfg"


def is_virtualenv(path: Path) -> bool:
    """True when *path* is the root directory of a Python virtual environment.

    Judged solely by the presence of a regular ``pyvenv.cfg`` file (not a symlink)
    directly inside *path* (PEP 405), so the verdict does not depend on the directory's
    name and a symlinked marker cannot silently prune a directory. Returns ``False``,
    and never raises, for a file, a missing path, or a directory that cannot be read.
    """
    try:
        st = os.lstat(path / _MARKER_NAME)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def is_under_virtualenv(path: Path, root: Path) -> bool:
    """True when *path* sits inside a virtualenv somewhere below *root*.

    The ancestor form of :func:`is_virtualenv`, for the gates that filter an
    already-discovered path (``rglob`` + a component test) instead of pruning
    directories during a walk. Those cannot prune, so they must ask about the whole
    chain.

    *root* is exclusive and bounds the search: a marker on *root* itself is ignored,
    because the caller deliberately chose to scan it and one stray file must not blank
    the entire run. Stopping there also keeps the walk from escaping upward into
    directories the caller never asked about, so a *path* not strictly below *root* is
    never under a virtualenv: nothing at or above *root* is examined.

    Membership is lexical: *path* and *root* must be spelled alike (both resolved, or
    both unresolved; both absolute, or both relative), otherwise the answer is False.
    """
    if root not in path.parents:
        return False
    below_root = takewhile(lambda parent: parent != root, path.parents)
    return any(is_virtualenv(parent) for parent in below_root)

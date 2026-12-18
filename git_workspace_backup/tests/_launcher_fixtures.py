#!/usr/bin/env python3
"""Fixtures for the Toolkit Launcher suites: a checkout holding a copy of its client.

Deliberately not named ``test_*``, so the aggregator's discover skips it.

The client is found by the same seam the tool uses: in an enclosing repository that is
``utilities/stable_launcher/src/launcher_client.py``, and in a standalone copy, whose folders
do not match that layout, it is None, so every case that needs the real client skips there. Each
copy is planted in a temporary checkout, :func:`point_at` moves the seam's location into
it, and it is imported inside :func:`fresh_client_import`, so no case sees another's copy
and none leaves its import behind.
"""

from __future__ import annotations

import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import _fixtures as fx  # noqa: F401 - installs the src/ bootstrap

import backup_launcher

#: The backup's script, as the launcher's allowlist names it relative to the checkout root.
ENTRY = "projects/development_tools/git_workspace_backup/git_workspace_backup.py"
#: An obvious fake launcher executable, as a healthy ``locate`` prints it.
FIXTURE_LAUNCHER = "/opt/fixture-launcher/Toolkit Launcher.app/Contents/MacOS/launcher"
#: A loaded agent's ``launchctl print`` whose LWCR keys on its program's cdhash: the shape
#: launchd_agent's classifier reads, with fake values only.
CDHASH_PRINT = (
    "gui/501/local.workspace-backup.daily = {\n"
    "\tstate = not running\n"
    "\tLWCR = {\n"
    '\t\t"reqs" => {\n'
    '\t\t\t"cdhash" => {\n'
    "\t\t\t}\n"
    "\t\t}\n"
    "\t}\n"
    "}\n"
)
#: Why a case that needs the real client skips: this tree does not hold one.
NO_CLIENT_HERE = "this tree holds no launcher_client (an export ships none)"


@contextmanager
def fresh_client_import() -> Iterator[None]:
    """Run the body with no ``launcher_client`` imported, and restore both lists after.

    The seam imports the client by name, so a copy imported by an earlier case would answer
    for this one's; sys.modules and sys.path are each put back whole on exit.
    """
    with mock.patch.dict(sys.modules), mock.patch.object(sys, "path", list(sys.path)):
        sys.modules.pop(backup_launcher.CLIENT_MODULE, None)
        yield


def real_client_file() -> "Path | None":
    """This tree's own launcher_client.py, found by the tool's seam; None in an export.

    Asked from the module's real location even inside a case that has pointed the seam
    elsewhere, since the question is what THIS tree holds.
    """
    real = Path(str(backup_launcher.__file__)).resolve()
    with fresh_client_import(), mock.patch.object(backup_launcher, "_LOCATION", real):
        client = backup_launcher.load_launcher_client()
        return None if client is None else Path(str(client.__file__))


def location_in(root: Path) -> Path:
    """Where ``backup_launcher`` sits in an enclosing-repository checkout at *root*."""
    return root / backup_launcher.LAYOUT


def point_at(root: Path) -> "mock._patch[Path]":
    """A patch moving the seam's location into the enclosing-repository checkout at *root*."""
    return mock.patch.object(backup_launcher, "_LOCATION", location_in(root))


def plant_client(root: Path, *, with_cli: bool = True) -> Path:
    """Make *root* a checkout holding a copy of this tree's client; return *root*.

    It holds ``.git`` and the client at the expected layout; :func:`point_at` it for the
    seam to find it.

    *with_cli* adds an empty stand-in ``stable_launcher.py`` beside the client's ``src/``,
    which is all the client checks before it asks the CLI; no case ever runs it. Callers
    skip first when :func:`real_client_file` is None.
    """
    source = real_client_file()
    assert source is not None, NO_CLIENT_HERE
    (root / ".git").mkdir(parents=True, exist_ok=True)
    folder = root / backup_launcher.CLIENT_FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, folder / f"{backup_launcher.CLIENT_MODULE}.py")
    if with_cli:
        (folder.parent / "stable_launcher.py").write_text(
            "", encoding="utf-8", newline="\n"
        )
    return root

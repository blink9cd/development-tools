"""The stable name of a path an agent will keep: a Homebrew keg's ``opt`` link.

Why this exists
---------------
An installed plist outlives the version that wrote it. Homebrew puts each version of a
formula in its own folder, ``<prefix>/Cellar/<formula>/<version>``, and removes the old one
after an upgrade, while ``<prefix>/opt/<formula>`` always links to the current one. A script
that resolves its own path, and a virtual environment's ``sys.executable`` on a framework
build, both name the versioned folder, so an agent storing either stops working at the next
upgrade.

Entry point assumptions
-----------------------
Import-only and private to launchd_agent, which re-exports every public name here: callers
import these from launchd_agent, never from this module.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

#: The folder of a Homebrew prefix that holds every formula's versions.
_CELLAR: Final = "Cellar"
#: The folder of a Homebrew prefix that links each formula to its current version.
_OPT: Final = "opt"
#: The parts of a keg's folder from the Cellar on: itself, the formula, and the version.
_KEG_DEPTH: Final = 3


def stable_path(path: Path) -> Path:
    """*path* through its formula's ``opt`` link, or *path* itself when that is not the same.

    Only a path inside a keg its ``opt`` link names now is respelled. Another version's
    keeps its own path: through the link it would reach a different version's file. Links
    inside the keg are not followed, so a virtual environment's ``python`` stays its own.
    """
    if _CELLAR not in path.parts:
        return path
    at = path.parts.index(_CELLAR)
    keg = Path(*path.parts[: at + _KEG_DEPTH])
    if len(path.parts) < at + _KEG_DEPTH:
        return path
    link = Path(*path.parts[:at]) / _OPT / path.parts[at + 1]
    try:
        current = link.samefile(keg)
    except OSError:
        # No link, or no keg: nothing says the two spellings are one folder.
        return path
    return link / path.relative_to(keg) if current else path

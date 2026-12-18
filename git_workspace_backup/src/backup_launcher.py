"""The Toolkit Launcher, reached only by location: whether the agent runs through it.

Why this exists
---------------
launchd keys a venv agent's launch constraint (its LWCR) on the interpreter's cdhash, so an
interpreter upgrade kills the agent's next launch. Started through the stably signed
launcher, the agent is keyed on the launcher's signing identity instead. The launcher lives
at ``utilities/stable_launcher`` in an enclosing repository, which this tool does not ship:
a standalone copy has no launcher, and must install the direct form exactly as before.

So the launcher's client is never imported by name. :func:`load_launcher_client` looks for
it under one root only, with no search upward: the folder as many levels above this module
as its expected relative path (:data:`LAYOUT`) has parts, taken only when this module sits at
exactly that path under it and it holds ``.git``. An export lays the tool out under other
folder names, and a copy that is no checkout holds no ``.git``, so a same-named folder
planted above either is never reached. No client found means the direct form; a client found
whose launcher is present but not healthy means install refuses.

Entry point assumptions: import-only, standard library plus this tool's own modules. Every
``locate`` call goes through the caller's ``RunCmd``, so a test's runner answers it.
"""

from __future__ import annotations

import importlib
import importlib.machinery
import sys
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from types import ModuleType

from backup_checkout import Refused
from backup_proc import RunCmd

#: Where the launcher's client sits, relative to the checkout root.
CLIENT_FOLDER = PurePosixPath("utilities/stable_launcher/src")
#: The client's module name, imported only from CLIENT_FOLDER.
CLIENT_MODULE = "launcher_client"
#: What marks a checkout's root: a folder in a primary checkout, a file in a linked worktree.
_CHECKOUT_MARKER = ".git"
#: Expected path relative to the enclosing-repository root: the only layout accepted.
LAYOUT = PurePosixPath(
    "projects/development_tools/git_workspace_backup/src/backup_launcher.py"
)
#: Where this module sits. Read at call time, so a test can point it into another tree.
_LOCATION = Path(__file__).resolve()
#: Why a launcher form cannot be built or read: its client is not in this checkout.
NO_CLIENT = "launcher form, but launcher_client is not in this tree"


def launcher_root(location: Path) -> "Path | None":
    """The enclosing-repository root holding *location*, or None: never a search upward.

    The root is the folder as many levels above *location* as :data:`LAYOUT` has parts,
    taken only when *location* is exactly that path under it, part for part, and it holds
    ``.git`` (a folder in a primary checkout, a file in a linked worktree).
    """
    depth = len(LAYOUT.parts)
    if len(location.parts) <= depth or location.parts[-depth:] != LAYOUT.parts:
        return None
    root = location.parents[depth - 1]
    return root if (root / _CHECKOUT_MARKER).exists() else None


def load_launcher_client() -> "ModuleType | None":
    """The launcher client at this module's enclosing-repository root, imported; None when absent.

    Looked up in its own folder first, so a missing client reads as missing rather than as
    a same-named module found elsewhere on sys.path.
    """
    root = launcher_root(_LOCATION)
    if root is None:
        return None
    folder = str(root / CLIENT_FOLDER)
    if importlib.machinery.PathFinder.find_spec(CLIENT_MODULE, [folder]) is None:
        return None
    if folder not in sys.path:
        sys.path.insert(0, folder)
    return importlib.import_module(CLIENT_MODULE)


def agent_script(file: str) -> Path:
    """The script path an agent is given for the CLI at *file*: symlinks resolved.

    Resolved, as ``git rev-parse --show-toplevel`` resolves the checkout the launcher's
    allowlist is built from, so the two strings match exactly through a symlinked checkout.
    """
    return Path(file).resolve()


def resolve_launcher(
    python: str, script: Path, *, run: RunCmd, platform: str
) -> "str | None":
    """The launcher executable the agent for *script* should start through, or None.

    None, the direct form, when this tool's enclosing-repository root holds no launcher client (see
    :func:`load_launcher_client`), off macOS, or
    when the launcher's CLI is not there. Refused, with the reinstall line, when the launcher
    is present but ``locate`` does not answer healthy (a re-run line instead when the
    launcher's allowlist refused the pair). *python* is passed exactly as given:
    a spelling the launcher did not allowlist fails here rather than being canonicalized.
    """
    client = load_launcher_client()
    if client is None:
        return None

    def locate_run(argv: Sequence[str], timeout: float) -> "tuple[int, str, str]":
        return run(argv, None, timeout)

    try:
        launcher = client.select_launcher(
            python, str(script), run=locate_run, platform=platform
        )
    except client.LauncherRefused as exc:
        # The client's str() is already the whole refusal sentence: never worded again.
        raise Refused(str(exc)) from exc
    return None if launcher is None else str(launcher)


def launcher_program(
    launcher: str, python: str, script: str, script_args: Sequence[str]
) -> "list[str]":
    """The launcher form of the agent's ProgramArguments, built by the client itself.

    The client is loaded from this tool's enclosing-repository root, the one install located the
    launcher through; ValueError when it holds none.
    """
    client = load_launcher_client()
    if client is None:
        raise ValueError(NO_CLIENT)
    argv = client.program_arguments(python, script, script_args, launcher=launcher)
    return [str(arg) for arg in argv]

#!/usr/bin/env python3
"""Own the one way a gate reads its own ``[tool.<name>]`` config out of a pyproject.

Why this exists
---------------
A gate, a tool that checks a tree, usually carries standing config (exclude lists,
allow lists, exempt lists) in a ``[tool.<name>]`` table in the repository's
``pyproject.toml``. Reading it correctly is four separate decisions, and all four
are easy to get subtly wrong in a way no test of the *gate* would notice:

1. **Where to look.** The nearest ``pyproject.toml`` at or above the target path,
   never the process working directory, because the same files otherwise pass from
   one cwd and fail from another.
2. **What absence means.** No pyproject, no table, or no key are all legitimately
   "no config" and must yield an empty list. Absence is not an error.
3. **What malformed means.** A file that will not parse, or a key holding
   something other than a list of strings, must stop the gate. This is the half
   that matters: a reader that treated unparseable config as empty would silently
   shrink the set of things being checked and still print PASS, the exact false
   clean a gate exists to prevent.
4. **What the paths are relative to.** The directory of the pyproject that
   supplied them, so an entry means the same thing regardless of who is asking.

That is a policy, not a snippet, so it is decided once, here.

What it owns, and what it deliberately does not
-----------------------------------------------
It owns path-list keys: given a table name and some key names, it returns each
key's value as resolved :class:`~pathlib.Path` objects. The table name and the key
names are both parameters, so nothing about any one consumer is baked in, which is
the property :func:`read_path_lists`'s tests pin by reading two different tables
out of one document.

It also owns what such an entry means once resolved, which is the half that drifts
most quietly because every tool re-decides it in passing:

* :func:`is_under`: an entry names a subtree, not one path. A tool that compared
  for equality would silently walk into everything below a directory its config
  excluded, and report PASS on files nobody meant to check.
* :func:`dead_paths`: an entry that no longer resolves is stale config that gates,
  unless it was declared prospective. Without that, an allow/exempt list keeps
  excusing folders that no longer exist, so the exclusion outlives the reason for
  it and nothing ever says so.

It does not own:

* **Scalar config.** A boolean marker key is read by whoever cares;
  :func:`read_tool_table` hands back the raw table, values exactly as ``tomllib``
  parsed them, and validating a scalar there is the caller's job. Validating and
  resolving values of every type here would trade the precise path-list contract
  for checks each caller would have to repeat anyway.
* **The consumer's resolved shape.** A gate's own ``Config`` dataclass names its
  keys (``allow`` / ``exempt`` / ``paths``) and stays with that gate. This module
  hands back a plain mapping and takes no view on what the keys mean.

An honestly narrow library beats one that claims to be generic and hardcodes a
table name, so the boundary above is the contract, not an apology for it.

Entry point assumptions
-----------------------
Both filesystem touches are injected (``is_file`` / ``read_text``), so a
consumer's tests can drive every branch, including the unreadable-file one,
without a real tree. On its own the module only resolves paths and, on the unbounded
walk, checks whether a folder is world-writable or a git checkout's root. It imports
``tomllib``, so it requires Python 3.11+, and ``nested_checkout`` from the folder
beside its own. It holds no state.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Container, Iterable, Sequence
from pathlib import Path

# nested_checkout owns the authoritative ".git" checkout-root test so upward walks
# stop at the enclosing repository root instead of adopting parent configs.
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "nested_checkout"))
sys.path.insert(0, str(_HERE / "src"))

import nested_checkout  # noqa: E402 - import follows the sys.path bootstrap above

# The config file this library walks up to find. One name, one place.
_PYPROJECT_NAME = "pyproject.toml"
# The top-level table every per-tool table nests under: [tool.<name>].
_TOOL_KEY = "tool"

# Everything ``Path.resolve`` raises for a path it cannot follow: ``ValueError`` for an
# embedded NUL (or a lone surrogate), ``OSError`` for a refusal from the filesystem, and
# ``RuntimeError`` for a symlink loop on interpreters before 3.13.
_UNRESOLVABLE = (ValueError, OSError, RuntimeError)

# Filesystem seams. Injected rather than called directly so a consumer's tests can
# reach the malformed/unreadable branches without writing a real file: inject the
# seam, never let a black-box test touch the host.
IsFileFn = Callable[[Path], bool]  # is this path an existing regular file?
IsDirFn = Callable[[Path], bool]  # is this path an existing directory?
ReadTextFn = Callable[[Path], str]  # read a file's text, or raise
# Does a configured path still resolve? The caller decides what that means (is_dir
# for a list of folders, exists for a mixed list), because only it knows what kind
# of thing its own config names.
ExistsFn = Callable[[Path], bool]


def default_is_file(path: Path) -> bool:
    """The real :data:`IsFileFn`: true when *path* is an existing regular file."""
    return path.is_file()


def default_is_dir(path: Path) -> bool:
    """The real :data:`ExistsFn` for folder config: true when *path* is a directory."""
    return path.is_dir()


def default_read_text(path: Path) -> str:
    """The real :data:`ReadTextFn`: read *path* as UTF-8.

    The encoding is explicit and lives here once. Falling back to the platform
    default would make a pyproject holding a non-ASCII string readable on one
    machine and a ``UnicodeDecodeError`` on another, and since that error is
    caught and re-raised as :class:`ConfigError`, the difference would surface as
    a gate that mysteriously exits 2 on one developer's box.
    """
    return path.read_text(encoding="utf-8")


class ConfigError(Exception):
    """Exit-2-class failure: a tool's pyproject config could not be trusted.

    Raised for a pyproject that cannot be read or parsed (one nested too deeply to
    parse included), for a key whose value is not a list of strings or holds an entry
    that cannot be a path, and for a target path the walk cannot resolve. It is the
    ONLY exception the readers let a pyproject's content raise. Never raised for
    *absent* config, which is a legitimate empty result: the distinction between "no
    config" and "config I cannot interpret" is the whole point of the type.
    """


def _shown(pyproject: Path, start: Path, *, is_file: IsFileFn) -> Path:
    """*pyproject* as a diagnostic names it: relative to the directory the walk began in.

    Every consumer prints a :class:`ConfigError` on stderr, so an absolute path there
    would carry the home directory into each gate's output. The walk only ever finds a
    file at or above that directory, so the relative form is always a run of ``..``
    segments and the file name: still the one file to edit, read against the very
    target the caller passed. A file target's walk effectively begins in its parent, so
    measuring from the file itself would name a sibling pyproject ``../pyproject.toml``,
    pointing one directory too high.
    """
    here = start.resolve()
    origin = here.parent if is_file(here) else here
    return Path(os.path.relpath(pyproject, origin))


def _reason(exc: Exception) -> str:
    """*exc* as a diagnostic quotes it, without the absolute path an OSError carries.

    ``str(OSError)`` appends the error's ``filename``, the absolute pyproject path,
    so an OSError contributes only its ``strerror``, or its type name when it has none.
    """
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc)


def _bounded_ancestors(start: Path, stop: Path) -> list[Path]:
    """Ancestors from resolved *start* up to resolved *stop*, or ``[]`` if outside."""
    here = _resolved_target(start)
    ceiling = _resolved_target(stop)
    if here != ceiling and ceiling not in here.parents:
        return []
    # Cut the walk to the bound before testing anything, rather than breaking out of it
    # partway: the guard above already proves the ceiling is on this list.
    upward = [here, *here.parents]
    return upward[: upward.index(ceiling) + 1]


# Private src/ helpers imported after the shared seams, ConfigError, and path helpers
# above are bound, then re-exported so callers import only pyproject_config.
from pjcfg_gates import (  # noqa: E402 - follows bound primitives imported by src/
    GateConfigSource as GateConfigSource,
    WalkDirFn as WalkDirFn,
    read_delegated_gate_path_lists as _read_delegated_gate_path_lists,
    read_gate_path_lists as read_gate_path_lists,
    read_gate_sources as read_gate_sources,
)
from pjcfg_ops import (  # noqa: E402 - follows bound primitives imported by src/
    ALLOWED_NON_STAGE_TABLES as ALLOWED_NON_STAGE_TABLES,
    GATES_FILENAME as GATES_FILENAME,
    GLOBAL_ONLY_KEYS as GLOBAL_ONLY_KEYS,
    OPS_ONLY_TABLES as OPS_ONLY_TABLES,
    REPO_BOUNDED_KEYS as REPO_BOUNDED_KEYS,
    _is_world_writable as _is_world_writable,
    _parse as _parse,
    _require_string_list as _require_string_list,
    _resolve_safe as _resolve_safe,
    _resolved_list as _resolved_list,
    _resolved_target as _resolved_target,
    _tool_table as _tool_table,
    _tool_table_optional as _tool_table_optional,
    find_repo_root as find_repo_root,
    read_ops_config as read_ops_config,
    validate_exclude_glob as validate_exclude_glob,
)


def nearest(start: Path, *, is_file: IsFileFn, stop: Path | None = None) -> Path | None:
    """The nearest ``pyproject.toml`` at or above *start*, or ``None`` when there is none.

    The walk with the parse taken off it, for a consumer that needs to know which file
    would answer before, or without, reading it. :func:`chain` needs exactly that:
    telling one source from another by identity.

    When *stop* is given, the walk is bounded at *stop* (matching :func:`chain`).
    Otherwise, it stops before any POSIX world-writable directory (such as ``/tmp``)
    and after the nearest enclosing git checkout root. Raises :class:`ConfigError`
    when *start* or *stop* cannot be resolved.
    """
    if stop is not None:
        for candidate in _bounded_ancestors(start, stop):
            pyproject = candidate / _PYPROJECT_NAME
            if is_file(pyproject):
                return pyproject
        return None
    here = _resolved_target(start)
    real_fs = is_file is default_is_file
    for candidate in (here, *here.parents):
        if real_fs and _is_world_writable(candidate):
            return None
        pyproject = candidate / _PYPROJECT_NAME
        if is_file(pyproject):
            return pyproject
        if real_fs and nested_checkout.is_nested_checkout(candidate):
            return None
    return None


def chain(start: Path, *, stop: Path, is_file: IsFileFn) -> tuple[Path, ...]:
    """Every ``pyproject.toml`` from *start* up to and including *stop*, nearest first.

    For config that accumulates down a tree rather than being answered by one file:
    a nested project's declarations adding to what the checkout root declares instead
    of replacing them. Bounded by *stop* deliberately so config above the checkout
    cannot change a verdict. A *start* outside *stop* yields ``()``; an unresolvable
    *start* or *stop* raises :class:`ConfigError`.
    """
    return tuple(
        candidate / _PYPROJECT_NAME
        for candidate in _bounded_ancestors(start, stop)
        if is_file(candidate / _PYPROJECT_NAME)
    )


# fuzz-target
def read_tool_table(
    start: Path,
    *,
    table: str,
    is_file: IsFileFn,
    read_text: ReadTextFn,
    stop: Path | None = None,
) -> tuple[Path, dict[str, object]] | None:
    """The nearest pyproject above *start* and its raw ``[tool.<table>]`` table.

    The walk paired with the parse, for consumers whose keys are not path lists.
    :func:`read_path_lists` answers "what paths does my table declare?"; a table
    holding sub-tables (a scope-keyed mapping) cannot be asked that and still needs
    this identical policy: nearest pyproject above the target rather than the cwd,
    absence is empty, malformed stops the gate. Handing the walk over is what keeps
    that decision in one place instead of being re-made, and re-broken, per tool.

    Returns ``None`` when the walk finds no ``pyproject.toml`` at all, and
    ``(pyproject, {})`` when it finds one that declares no such table. Those two are
    deliberately distinct: the caller needs the file in the second case, both as the
    directory its entries resolve against and to name in a diagnostic.

    Values come back exactly as ``tomllib`` parsed them. Validating their shape is
    the caller's job, because only it knows what shape its own keys should have,
    which is the same boundary :func:`read_path_lists` draws by owning path lists
    and nothing else. A malformed or unreadable file raises :class:`ConfigError`,
    and so does one nested too deeply to parse, or a *start* that cannot be resolved.
    """
    pyproject = nearest(start, is_file=is_file, stop=stop)
    if pyproject is None:
        return None
    shown = _shown(pyproject, start, is_file=is_file)
    data = _parse(pyproject, read_text, shown=shown)
    return pyproject, _tool_table(data, table, pyproject=shown)


def read_path_lists_if_present(
    start: Path,
    *,
    table: str,
    keys: Sequence[str],
    is_file: IsFileFn,
    read_text: ReadTextFn,
    stop: Path | None = None,
    allow_outside_base: bool = False,
) -> dict[str, list[Path]] | None:
    """Like :func:`read_path_lists`, returning ``None`` when ``[tool.<table>]`` is absent."""
    if table not in OPS_ONLY_TABLES:
        delegated = _read_delegated_gate_path_lists(
            start,
            table=table,
            keys=keys,
            is_file=is_file,
            read_text=read_text,
            stop=stop,
            allow_outside_base=allow_outside_base,
        )
        if delegated is not None:
            return delegated
    pyproject = nearest(start, is_file=is_file, stop=stop)
    if pyproject is None:
        return None
    shown = _shown(pyproject, start, is_file=is_file)
    values = _tool_table_optional(
        _parse(pyproject, read_text, shown=shown), table, pyproject=shown
    )
    if values is None:
        return None
    return {
        key: _resolved_list(
            values,
            key,
            base=pyproject.parent,
            pyproject=shown,
            table=table,
            allow_outside_base=allow_outside_base,
        )
        for key in keys
    }


# fuzz-target
def read_path_lists(
    start: Path,
    *,
    table: str,
    keys: Sequence[str],
    is_file: IsFileFn,
    read_text: ReadTextFn,
    stop: Path | None = None,
    allow_outside_base: bool = False,
) -> dict[str, list[Path]]:
    """Each of *keys* from ``[tool.<table>]`` in the nearest pyproject above *start*.

    Walks *start* and its ancestors (bounded by the finite parent chain) for a
    ``pyproject.toml``; the first one found supplies every key, in one walk and one
    parse. Each value is an optional list of relative path strings, resolved against
    that file's own directory. Absolute entries are always rejected, and entries that
    escape the pyproject's directory are rejected unless *allow_outside_base* is true.

    Every requested key is present in the result, mapped to ``[]`` when the
    pyproject, the table, or the key is absent, so a caller can index the mapping
    directly instead of guarding each lookup. A malformed/unreadable file, a value
    that is not a list of strings, an absolute or escaping entry, or an entry that
    cannot be resolved as a path (it holds a NUL, say) raises :class:`ConfigError`.
    """
    found = read_path_lists_if_present(
        start,
        table=table,
        keys=keys,
        is_file=is_file,
        read_text=read_text,
        stop=stop,
        allow_outside_base=allow_outside_base,
    )
    return {key: [] for key in keys} if found is None else found


def is_under(path: Path, roots: Sequence[Path]) -> bool:
    """True when *path* resolves to one of *roots* or sits beneath one, else ``False``."""
    try:
        resolved = _resolve_safe(path)
    except _UNRESOLVABLE:
        return False
    return any(resolved == root or root in resolved.parents for root in roots)


def dead_paths(
    configured: Iterable[Path], prospective: Container[Path], *, exists: ExistsFn
) -> tuple[list[Path], list[Path]]:
    """Split *configured* entries that no longer resolve into ``(gating, absent)``.

    A configured path that has gone away is stale config and belongs in the first
    (gating) list, so an allow/exempt/exclude list cannot rot silently: the
    exclusion would otherwise outlive whatever justified it, with nothing to say so.

    An entry also listed in *prospective* goes to the second (non-gating) list
    instead: that is the curated hatch for a path that is legitimately absent right
    now: gitignored, created on demand, or present in the primary checkout and not
    in a linked worktree. It is still reported, because an unexplained silence is
    how the first list stops being trusted. Both lists are sorted for a stable
    report.
    """
    dead = sorted(path for path in configured if not exists(path))
    gating = [path for path in dead if path not in prospective]
    absent = [path for path in dead if path in prospective]
    return gating, absent

#!/usr/bin/env python3
"""Private TOML/path helpers, policy constants, repo-root discovery, and ops config.

Private helper module under ``src/``, re-exported by
``pyproject_config.py``. Holds shared TOML/path validation helpers, policy constants,
``validate_exclude_glob``, ``find_repo_root``, and ``read_ops_config``.
"""

from __future__ import annotations

import os
import stat
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType

# Sibling helper library resolved from this file's location.
sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent.parent / "nested_checkout")
)

import nested_checkout  # noqa: E402 - import follows the sys.path bootstrap above
from pyproject_config import (  # noqa: E402 - parent facade owns these shared primitives
    _PYPROJECT_NAME,
    _TOOL_KEY,
    _UNRESOLVABLE,
    ConfigError,
    IsDirFn,
    IsFileFn,
    ReadTextFn,
    _reason,
    _shown,
    default_is_dir,
    default_is_file,
    default_read_text,
)

# Subdirectory under a repository root holding operational tool config files.
_OPS_CONFIG_REL = Path("config") / "ops"
# Git checkout marker name for injected fake-FS is_dir checks.
_GIT_MARKER = ".git"

#: Filename for per-directory gate overrides.
GATES_FILENAME: str = ".gates.toml"

#: Non-stage tables allowed inside ``.gates.toml`` alongside stage tables.
ALLOWED_NON_STAGE_TABLES: frozenset[str] = frozenset(
    {"mypy", "gate_tree", "web_subjects", "gate_cache"}
)

#: Policy keys permitted only at the repository root (rejected in nested ``.gates.toml``).
GLOBAL_ONLY_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "dep_audit": frozenset({"offline"}),
        "cli_doc_consistency": frozenset({"run_help", "check_positionals"}),
        "context_budget": frozenset({"default_budget_words"}),
        "pyproject_lint": frozenset({"forbid_root_tool_tables"}),
    }
)

#: ``(stage, key)`` pairs allowed to reference siblings anywhere inside the repo root.
REPO_BOUNDED_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "mypy": frozenset({"extra_paths"}),
        "claim_check": frozenset({"bases"}),
        "swift_gate": frozenset({"exclude"}),
    }
)

#: Directory names pruned unconditionally during downward ``.gates.toml`` discovery.
_PRUNE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)

#: Tables owned strictly by operational / repo-level tools (never delegated to
#: layered ``.gates.toml`` / ``config/gates/`` discovery in ``read_path_lists``).
OPS_ONLY_TABLES: frozenset[str] = frozenset(
    {
        "agent_status",
        "actions_minutes",
        "bug_report_export",
        "build_toolkit",
        "check_pass",
        "ci",
        "gate_hook",
        "gate_tree",
        "gate_tree_sweep",
        "install_prereqs",
        "memory_doctor",
        "windows",
        "workspace_backup",
    }
)


def _validate_config_name(name: str, *, kind: str) -> None:
    """Reject empty or path-traversing tool/stage names before joining onto a path."""
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or ".." in name
        or "\x00" in name
    ):
        raise ConfigError(f"invalid {kind} name")


def _require_string_list(
    raw: object, *, key: str, pyproject: Path, table: str
) -> list[str]:
    """Return *raw* as a list of strings, or raise :class:`ConfigError`."""
    if not isinstance(raw, list) or any(not isinstance(entry, str) for entry in raw):
        raise ConfigError(
            f"[tool.{table}] {key} in {pyproject} must be a list of strings"
        )
    return raw


def _tool_table_optional(
    data: object, table: str, *, pyproject: Path = Path(_PYPROJECT_NAME)
) -> dict[str, object] | None:
    """The ``[tool.<table>]`` sub-table of *data*, ``None`` when absent, or ConfigError."""
    if not isinstance(data, dict) or _TOOL_KEY not in data:
        return None
    tool = data[_TOOL_KEY]
    if not isinstance(tool, dict):
        raise ConfigError(f"[{_TOOL_KEY}] in {pyproject} must be a table")
    if table not in tool:
        return None
    found = tool[table]
    if not isinstance(found, dict):
        raise ConfigError(f"[{_TOOL_KEY}.{table}] in {pyproject} must be a table")
    return found


def _tool_table(
    data: object, table: str, *, pyproject: Path = Path(_PYPROJECT_NAME)
) -> dict[str, object]:
    """The ``[tool.<table>]`` sub-table of parsed *data*, or ``{}`` when absent."""
    found = _tool_table_optional(data, table, pyproject=pyproject)
    return {} if found is None else found


def _resolve_safe(path: Path) -> Path:
    """Resolve *path*, rejecting embedded NUL bytes on every platform."""
    if "\x00" in str(path):
        raise ValueError("embedded null byte")
    return path.resolve()


def _path_fault(exc: Exception) -> str:
    """Why ``Path.resolve`` refused a path, without quoting the path or error text."""
    if isinstance(exc, ValueError):
        return "it holds a character no file name can carry"
    return type(exc).__name__


def _resolved_target(path: Path) -> Path:
    """*path* resolved, or :class:`ConfigError` when it cannot be."""
    try:
        return _resolve_safe(path)
    except _UNRESOLVABLE as exc:
        raise ConfigError(
            f"cannot resolve the path to search for a {_PYPROJECT_NAME}: "
            f"{_path_fault(exc)}"
        ) from exc


def _resolved_list(
    values: dict[str, object],
    key: str,
    *,
    base: Path,
    pyproject: Path,
    table: str,
    allow_outside_base: bool = False,
) -> list[Path]:
    """Resolve ``values[key]`` against *base*, rejecting absolute or escaping paths."""
    raw = values.get(key)
    if raw is None:
        return []
    entries = _require_string_list(raw, key=key, pyproject=pyproject, table=table)
    resolved: list[Path] = []
    prefix = f"[tool.{table}] {key} in {pyproject} holds an entry"
    try:
        resolved_base = _resolve_safe(base)
        for entry in entries:
            pos = len(resolved) + 1
            if PurePosixPath(entry).is_absolute() or PureWindowsPath(entry).anchor:
                raise ConfigError(
                    f"{prefix} (number {pos}) that must be relative to the pyproject directory"
                )
            candidate = _resolve_safe(resolved_base / entry)
            if not allow_outside_base and not candidate.is_relative_to(resolved_base):
                raise ConfigError(
                    f"{prefix} (number {pos}) that escapes the pyproject directory"
                )
            resolved.append(candidate)
    except _UNRESOLVABLE as exc:
        # Named by 1-based position and never quoted: fault may be a control character.
        raise ConfigError(
            f"{prefix} (number {len(resolved) + 1}) that cannot be resolved as a path: "
            f"{_path_fault(exc)}"
        ) from exc
    return resolved


def _parse(
    config_file: Path, read_text: ReadTextFn, *, shown: Path
) -> dict[str, object]:
    """Parse *config_file*, converting read, decode, and recursion errors to ConfigError."""
    try:
        return tomllib.loads(read_text(config_file))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
        raise ConfigError(f"cannot read or parse {shown}: {_reason(exc)}") from exc
    except RecursionError as exc:
        raise ConfigError(
            f"cannot read or parse {shown}: it nests deeper than the parser can follow"
        ) from exc


def _is_world_writable(directory: Path) -> bool:
    """True on POSIX when *directory* is world-writable (e.g. ``/tmp``)."""
    if os.name != "posix":  # pragma: only-on win32
        return False
    try:  # pragma: only-on posix
        return bool(os.stat(directory).st_mode & stat.S_IWOTH)
    except OSError:  # pragma: only-on posix
        return False


def validate_exclude_glob(pattern: str, source: Path) -> str:
    """Validate an exclude glob *pattern* from *source*, or raise :class:`ConfigError`.

    Rejects empty/whitespace patterns, embedded NUL bytes, POSIX or Windows absolute
    or drive-prefixed paths, ``..`` segments in either separator form, and all-wildcard
    patterns that match everything (such as ``*``, ``**``, ``**/*``).
    """
    if "\x00" in pattern:
        raise ConfigError(
            f"invalid exclude glob in {source}: pattern holds a NUL character"
        )
    if not pattern.strip():
        raise ConfigError(
            f"invalid exclude glob in {source}: pattern must not be empty"
        )
    if PurePosixPath(pattern).is_absolute() or PureWindowsPath(pattern).anchor:
        raise ConfigError(f"invalid exclude glob in {source}: pattern must be relative")
    segments = [seg for seg in pattern.replace("\\", "/").split("/") if seg]
    if ".." in segments:
        raise ConfigError(
            f"invalid exclude glob in {source}: pattern must not contain '..' segments"
        )
    meaningful = [seg for seg in segments if seg != "."]
    if not meaningful or all(set(seg) == {"*"} for seg in meaningful):
        raise ConfigError(
            f"invalid exclude glob in {source}: pattern must not match everything"
        )
    return pattern


def find_repo_root(start: Path, *, is_dir: IsDirFn = default_is_dir) -> Path | None:
    """Return the nearest enclosing git checkout root at or above *start*, or ``None``.

    Stops before POSIX world-writable directories when running against the real
    filesystem, and uses ``nested_checkout.is_nested_checkout`` so both ``.git``
    directories and linked-worktree ``.git`` files are recognized. When a custom
    *is_dir* seam is injected, tests only ``is_dir(candidate / ".git")`` without
    touching disk.
    """
    here = _resolved_target(start)
    real_fs = is_dir is default_is_dir
    for candidate in (here, *here.parents):
        if real_fs and _is_world_writable(candidate):
            return None
        if real_fs:
            if nested_checkout.is_nested_checkout(candidate):
                return candidate
        elif is_dir(candidate / _GIT_MARKER):
            return candidate
    return None


def read_ops_config(
    repo_root: Path,
    tool_name: str,
    *,
    is_file: IsFileFn = default_is_file,
    read_text: ReadTextFn = default_read_text,
) -> tuple[Path | None, dict[str, object]]:
    """Read an operational tool's config from ``config/ops/<tool_name>.toml``.

    Precedence:
    1. ``<repo_root>/config/ops/<tool_name>.toml`` (top-level keys directly).
    2. ``<repo_root>/pyproject.toml`` ``[tool.<tool_name>]`` fallback.
    3. ``(None, {})`` when neither configures *tool_name*.

    Malformed or unreadable TOML at either location raises :class:`ConfigError`.
    """
    _validate_config_name(tool_name, kind="tool")
    root = _resolved_target(repo_root)
    ops_file = root / _OPS_CONFIG_REL / f"{tool_name}.toml"
    if is_file(ops_file):
        shown = _shown(ops_file, root, is_file=is_file)
        return ops_file, _parse(ops_file, read_text, shown=shown)
    pyproject = root / _PYPROJECT_NAME
    if is_file(pyproject):
        shown = _shown(pyproject, root, is_file=is_file)
        data = _parse(pyproject, read_text, shown=shown)
        table = _tool_table_optional(data, tool_name, pyproject=shown)
        if table is not None:
            return pyproject, table
    return None, {}

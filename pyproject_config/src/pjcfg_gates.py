#!/usr/bin/env python3
"""Layered gate configuration discovery and bounded path-list resolution.

Private helper module under ``src/``, re-exported by
``pyproject_config.py``. Implements ``read_gate_sources``, ``read_gate_path_lists``,
and the delegation helper used by ``read_path_lists``.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

# Sibling helper libraries resolved from this file's location.
_UTILITIES_DIR = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_UTILITIES_DIR / "nested_checkout"))
sys.path.insert(0, str(_UTILITIES_DIR / "venv_prune"))

import nested_checkout  # noqa: E402 - import follows the sys.path bootstrap above
import venv_prune  # noqa: E402 - import follows the sys.path bootstrap above
from pjcfg_ops import (  # noqa: E402 - sibling private module in src/
    _PRUNE_DIRS,
    GATES_FILENAME,
    GLOBAL_ONLY_KEYS,
    REPO_BOUNDED_KEYS,
    _is_world_writable,
    _parse,
    _path_fault,
    _resolve_safe,
    _resolved_target,
    _tool_table_optional,
    _validate_config_name,
    find_repo_root,
)
from pyproject_config import (  # noqa: E402 - parent facade owns these shared primitives
    _PYPROJECT_NAME,
    _UNRESOLVABLE,
    ConfigError,
    IsFileFn,
    ReadTextFn,
    _bounded_ancestors,
    _shown,
    default_is_file,
    default_read_text,
)

#: Relative directory under a repository root holding per-stage global gate configs.
_GATES_CONFIG_REL = Path("config") / "gates"

#: Key name subject to the nested-unit ancestor-exclude boundary guard.
_EXCLUDE_KEY = "exclude"

#: Seam yielding descendant ``.gates.toml`` files beneath a directory.
WalkDirFn = Callable[[Path], Iterable[Path]]


@dataclass(frozen=True)
class GateConfigSource:
    """One parsed config layer contributing to a gate stage's effective configuration."""

    path: Path
    base_dir: Path
    table: Mapping[str, object]
    is_legacy: bool


@dataclass(frozen=True)
class _WalkContext:
    """Resolved walk bounds, target paths, and injected seams for one gate lookup."""

    stage_name: str
    start: Path
    here: Path
    start_dir: Path
    ancestors_down: tuple[Path, ...]
    effective_root: Path | None
    is_file: IsFileFn
    read_text: ReadTextFn


def _build_walk_context(
    stage_name: str,
    start: Path,
    *,
    stop: Path | None,
    is_file: IsFileFn,
    read_text: ReadTextFn,
) -> _WalkContext:
    """Resolve *start*, walk bounds, ancestor chain (root-down), and effective root."""
    _validate_config_name(stage_name, kind="stage")
    here = _resolved_target(start)
    start_dir = here.parent if is_file(here) else here
    ancestors_down, effective_root = _walk_ancestors_and_root(
        stage_name, start_dir, stop=stop, is_file=is_file
    )
    return _WalkContext(
        stage_name,
        start,
        here,
        start_dir,
        ancestors_down,
        effective_root,
        is_file,
        read_text,
    )


def _walk_ancestors_and_root(
    stage_name: str, start_dir: Path, *, stop: Path | None, is_file: IsFileFn
) -> tuple[tuple[Path, ...], Path | None]:
    """Compute ``(ancestors_down, effective_root)`` bounded by *stop* or repo root."""
    if stop is not None:
        ceiling = _resolved_target(stop)
        return tuple(reversed(_bounded_ancestors(start_dir, ceiling))), ceiling

    if is_file is default_is_file:
        repo_root = find_repo_root(start_dir)
        if repo_root is not None:
            return tuple(reversed(_bounded_ancestors(start_dir, repo_root))), repo_root
        upward: list[Path] = []
        for candidate in (start_dir, *start_dir.parents):
            if _is_world_writable(candidate):
                break
            upward.append(candidate)
    else:
        upward = [start_dir, *start_dir.parents]

    ancestors_down = list(reversed(upward))
    gate_rel = _GATES_CONFIG_REL / f"{stage_name}.toml"
    for candidate in upward:
        if is_file(candidate / gate_rel):
            idx = ancestors_down.index(candidate)
            return tuple(ancestors_down[idx:]), candidate

    effective_root = next(
        (
            d
            for d in ancestors_down
            if is_file(d / _PYPROJECT_NAME) or is_file(d / GATES_FILENAME)
        ),
        None,
    )
    return tuple(ancestors_down), effective_root


def _should_skip_dir(current: Path, name: str) -> bool:
    """True when *name* under *current* is a cache, virtualenv, or nested checkout."""
    if name in _PRUNE_DIRS:
        return True
    child = current / name
    return venv_prune.is_virtualenv(child) or nested_checkout.is_nested_checkout(child)


def _walk_descendant_gates(start_dir: Path) -> list[Path]:
    """Find descendant ``.gates.toml`` files strictly beneath *start_dir* on disk."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(start_dir):
        current = Path(dirpath)
        dirnames[:] = [n for n in sorted(dirnames) if not _should_skip_dir(current, n)]
        if current != start_dir and GATES_FILENAME in filenames:
            found.append(current / GATES_FILENAME)
    return found


def _descendant_gates_files(
    ctx: _WalkContext, *, walk_down: bool, walk_dir: WalkDirFn | None
) -> list[Path]:
    """Return sorted descendant ``.gates.toml`` paths strictly beneath ``ctx.start_dir``."""
    if not walk_down or ctx.is_file(ctx.here):
        return []
    if walk_dir is not None:
        raw_paths = [_resolved_target(p) for p in walk_dir(ctx.start_dir)]
        filtered = [
            p
            for p in raw_paths
            if p.parent != ctx.start_dir and p.parent.is_relative_to(ctx.start_dir)
        ]
        return sorted(set(filtered), key=lambda p: p.relative_to(ctx.start_dir).parts)
    if ctx.is_file is not default_is_file or not ctx.here.is_dir():
        return []
    return _walk_descendant_gates(ctx.start_dir)


def _read_dot_gates_source(
    ctx: _WalkContext, gates_file: Path
) -> GateConfigSource | None:
    """Parse one ``.gates.toml``, enforce global-only keys, and extract ``[stage]``."""
    shown = _shown(gates_file, ctx.start, is_file=ctx.is_file)
    data = _parse(gates_file, ctx.read_text, shown=shown)
    if ctx.stage_name not in data:
        return None
    table = data[ctx.stage_name]
    if not isinstance(table, dict):
        raise ConfigError(f"[{ctx.stage_name}] in {shown} must be a table")
    base_dir = gates_file.parent
    forbidden = GLOBAL_ONLY_KEYS.get(ctx.stage_name, frozenset())
    if forbidden and base_dir != ctx.effective_root:
        bad_keys = sorted(key for key in table if key in forbidden)
        if bad_keys:
            raise ConfigError(
                f"[{ctx.stage_name}] in {shown} sets global-only key(s) "
                f"({', '.join(bad_keys)}) that are only allowed at the repository root"
            )
    return GateConfigSource(gates_file, base_dir, table, is_legacy=False)


def _collect_non_legacy_sources(
    ctx: _WalkContext, *, walk_down: bool, walk_dir: WalkDirFn | None
) -> tuple[list[GateConfigSource], list[GateConfigSource]]:
    """Return ``(global_sources, dot_gates_sources)`` for Tiers 1, 3, and 4."""
    global_sources: list[GateConfigSource] = []
    if ctx.effective_root is not None:
        gate_file = ctx.effective_root / _GATES_CONFIG_REL / f"{ctx.stage_name}.toml"
        if ctx.is_file(gate_file):
            shown = _shown(gate_file, ctx.start, is_file=ctx.is_file)
            data = _parse(gate_file, ctx.read_text, shown=shown)
            global_sources.append(
                GateConfigSource(gate_file, ctx.effective_root, data, is_legacy=False)
            )

    dot_files = [
        d / GATES_FILENAME
        for d in ctx.ancestors_down
        if ctx.is_file(d / GATES_FILENAME)
    ]
    dot_files.extend(
        _descendant_gates_files(ctx, walk_down=walk_down, walk_dir=walk_dir)
    )
    dot_sources: list[GateConfigSource] = []
    for gates_file in dot_files:
        src = _read_dot_gates_source(ctx, gates_file)
        if src is not None:
            dot_sources.append(src)
    return global_sources, dot_sources


def _collect_legacy_sources(ctx: _WalkContext) -> list[GateConfigSource]:
    """Collect Tier 2 ancestor ``pyproject.toml`` ``[tool.<stage_name>]`` sources."""
    legacy_sources: list[GateConfigSource] = []
    for directory in ctx.ancestors_down:
        pyproject = directory / _PYPROJECT_NAME
        if ctx.is_file(pyproject):
            shown = _shown(pyproject, ctx.start, is_file=ctx.is_file)
            data = _parse(pyproject, ctx.read_text, shown=shown)
            table = _tool_table_optional(data, ctx.stage_name, pyproject=shown)
            if table is not None:
                legacy_sources.append(
                    GateConfigSource(pyproject, directory, table, is_legacy=True)
                )
    return legacy_sources


def _collect_all_sources(
    stage_name: str,
    start: Path,
    *,
    stop: Path | None,
    walk_down: bool,
    is_file: IsFileFn,
    read_text: ReadTextFn,
    walk_dir: WalkDirFn | None,
    require_non_legacy: bool = False,
) -> tuple[_WalkContext, tuple[GateConfigSource, ...] | None]:
    """Build the walk context and collect layered sources in precedence order."""
    ctx = _build_walk_context(
        stage_name, start, stop=stop, is_file=is_file, read_text=read_text
    )
    if not ctx.ancestors_down:
        return ctx, (None if require_non_legacy else ())
    global_sources, dot_sources = _collect_non_legacy_sources(
        ctx, walk_down=walk_down, walk_dir=walk_dir
    )
    if require_non_legacy and not global_sources and not dot_sources:
        return ctx, None
    legacy_sources = _collect_legacy_sources(ctx)
    return ctx, tuple([*global_sources, *legacy_sources, *dot_sources])


def read_gate_sources(
    stage_name: str,
    start: Path,
    *,
    stop: Path | None = None,
    walk_down: bool = True,
    is_file: IsFileFn = default_is_file,
    read_text: ReadTextFn = default_read_text,
    walk_dir: WalkDirFn | None = None,
) -> tuple[GateConfigSource, ...]:
    """Collect layered gate config sources for *stage_name* from lowest to highest precedence.

    Precedence order:
    1. ``<repo_root>/config/gates/<stage_name>.toml``
    2. Ancestor ``pyproject.toml`` ``[tool.<stage_name>]`` from root down to *start*
    3. Ancestor ``<dir>/.gates.toml`` ``[<stage_name>]`` from root down to *start*
    4. Descendant ``<sub-dir>/.gates.toml`` ``[<stage_name>]`` when *walk_down* is true
    """
    _ctx, sources = _collect_all_sources(
        stage_name,
        start,
        stop=stop,
        walk_down=walk_down,
        is_file=is_file,
        read_text=read_text,
        walk_dir=walk_dir,
    )
    assert sources is not None  # require_non_legacy is False
    return sources


def _resolve_string_entries(
    ctx: _WalkContext,
    entries: list[str],
    *,
    key: str,
    shown: Path,
    resolved_base: Path,
    is_legacy: bool,
    allow_legacy_outside_base: bool,
) -> list[Path]:
    """Resolve and containment-check string path entries from a gate source."""
    is_repo_bounded = key in REPO_BOUNDED_KEYS.get(ctx.stage_name, frozenset())
    prefix = f"[{ctx.stage_name}] {key} in {shown} holds an entry"
    resolved: list[Path] = []
    try:
        resolved_root = (
            _resolve_safe(ctx.effective_root)
            if ctx.effective_root is not None
            else None
        )
        for entry in entries:
            pos = len(resolved) + 1
            if PurePosixPath(entry).is_absolute() or PureWindowsPath(entry).anchor:
                raise ConfigError(f"{prefix} (number {pos}) that must be relative")
            candidate = _resolve_safe(resolved_base / entry)
            if is_repo_bounded:
                if resolved_root is not None and not candidate.is_relative_to(
                    resolved_root
                ):
                    raise ConfigError(
                        f"{prefix} (number {pos}) that escapes the repository root"
                    )
            elif not (is_legacy and allow_legacy_outside_base):
                if not candidate.is_relative_to(resolved_base):
                    raise ConfigError(
                        f"{prefix} (number {pos}) that escapes the config directory"
                    )
            resolved.append(candidate)
    except _UNRESOLVABLE as exc:
        raise ConfigError(
            f"{prefix} (number {len(resolved) + 1}) that cannot be resolved as a path: "
            f"{_path_fault(exc)}"
        ) from exc
    return resolved


def _resolve_source_key_paths(
    ctx: _WalkContext,
    source: GateConfigSource,
    *,
    key: str,
    bool_self_keys: Collection[str],
    allow_legacy_outside_base: bool,
) -> list[Path]:
    """Resolve one *key* from a single *source*, enforcing containment and boundary guards."""
    raw = source.table.get(key)
    if raw is None:
        return []
    shown = _shown(source.path, ctx.start, is_file=ctx.is_file)
    resolved_base = _resolve_safe(source.base_dir)
    is_strict_ancestor_dot_gates = (
        not source.is_legacy
        and source.path.name == GATES_FILENAME
        and resolved_base != ctx.start_dir
        and ctx.start_dir.is_relative_to(resolved_base)
    )
    if isinstance(raw, bool):
        if key not in bool_self_keys:
            raise ConfigError(
                f"[{ctx.stage_name}] {key} in {shown} must be a list of strings"
            )
        candidates = [resolved_base] if raw else []
    else:
        if not isinstance(raw, list) or any(not isinstance(e, str) for e in raw):
            raise ConfigError(
                f"[{ctx.stage_name}] {key} in {shown} must be a list of strings"
            )
        candidates = _resolve_string_entries(
            ctx,
            raw,
            key=key,
            shown=shown,
            resolved_base=resolved_base,
            is_legacy=source.is_legacy,
            allow_legacy_outside_base=allow_legacy_outside_base,
        )
    if key == _EXCLUDE_KEY and is_strict_ancestor_dot_gates:
        return [c for c in candidates if not ctx.start_dir.is_relative_to(c)]
    return candidates


def _merge_sources_path_lists(
    ctx: _WalkContext,
    sources: Sequence[GateConfigSource],
    *,
    keys: Sequence[str],
    bool_self_keys: Collection[str],
    allow_legacy_outside_base: bool = False,
) -> dict[str, tuple[Path, ...]]:
    """Merge resolved paths for *keys* across *sources*, deduplicated in order."""
    merged: dict[str, list[Path]] = {key: [] for key in keys}
    seen: dict[str, set[Path]] = {key: set() for key in keys}
    for source in sources:
        for key in keys:
            paths = _resolve_source_key_paths(
                ctx,
                source,
                key=key,
                bool_self_keys=bool_self_keys,
                allow_legacy_outside_base=allow_legacy_outside_base,
            )
            for item in paths:
                if item not in seen[key]:
                    seen[key].add(item)
                    merged[key].append(item)
    return {key: tuple(values) for key, values in merged.items()}


def read_gate_path_lists(
    stage_name: str,
    start: Path,
    *,
    keys: Sequence[str],
    bool_self_keys: Collection[str] = (),
    stop: Path | None = None,
    walk_down: bool = True,
    is_file: IsFileFn = default_is_file,
    read_text: ReadTextFn = default_read_text,
    walk_dir: WalkDirFn | None = None,
) -> dict[str, tuple[Path, ...]]:
    """Read and merge path-list *keys* for *stage_name* across all layered gate sources."""
    ctx, sources = _collect_all_sources(
        stage_name,
        start,
        stop=stop,
        walk_down=walk_down,
        is_file=is_file,
        read_text=read_text,
        walk_dir=walk_dir,
    )
    assert sources is not None  # require_non_legacy is False
    return _merge_sources_path_lists(
        ctx, sources, keys=keys, bool_self_keys=bool_self_keys
    )


def read_delegated_gate_path_lists(
    start: Path,
    *,
    table: str,
    keys: Sequence[str],
    is_file: IsFileFn,
    read_text: ReadTextFn,
    stop: Path | None = None,
    allow_outside_base: bool = False,
) -> dict[str, list[Path]] | None:
    """Delegate ``read_path_lists_if_present`` when non-legacy gate config carries *table*."""
    ctx, sources = _collect_all_sources(
        table,
        start,
        stop=stop,
        walk_down=True,
        is_file=is_file,
        read_text=read_text,
        walk_dir=None,
        require_non_legacy=True,
    )
    if sources is None:
        return None
    merged = _merge_sources_path_lists(
        ctx,
        sources,
        keys=keys,
        bool_self_keys=(),
        allow_legacy_outside_base=allow_outside_base,
    )
    return {key: list(values) for key, values in merged.items()}

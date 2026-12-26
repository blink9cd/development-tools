"""Interactive and non-interactive scaffolding for ``--mode init``.

Discovers gitignored paths via ``backup_drift.list_ignored``, prompts on an interactive
TTY (or uses explicit options non-interactively) to classify each path as ``extras``,
``regenerable``, or ``skip``, and renders a standalone ``.workspace-backup.toml`` that
``backup_config.load_config`` validates directly.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import stdio_utf8

from backup_checkout import Refused
from backup_config import (
    DEFAULT_KEEP,
    ICLOUD_DRIVE,
    STANDALONE_CONFIG,
    expand_home,
)
from backup_drift import DriftError, list_ignored
from backup_fs import PRIVATE_FILE_MODE, atomic_write
from backup_proc import RunCmd
from backup_run import EXIT_OK

#: Default destination offered when ``--destination`` is omitted during init.
DEFAULT_DESTINATION = f"~/{ICLOUD_DRIVE.as_posix()}/workspace-backup"
_EXTRAS_CHOICES = frozenset({"e", "extras"})
_REGENERABLE_CHOICES = frozenset({"", "r", "regenerable"})
_SKIP_CHOICES = frozenset({"s", "skip"})
_YES_CHOICES = frozenset({"y", "yes"})
#: Glob metacharacters interpreted by ``backup_drift.pattern_matches`` (``fnmatchcase``).
_GLOB_META = re.compile(r"([*?\[])")


def escape_glob_pattern(path: str) -> str:
    """Escape ``fnmatch`` metacharacters so *path* matches only itself literally."""
    return _GLOB_META.sub(r"[\1]", path)


@dataclass(frozen=True)
class InitRequest:
    """Inputs for one ``--mode init`` run."""

    workspace: Path
    home: Path
    destination: "str | None"
    dry_run: bool
    apply: bool


def _toml_string(value: str) -> str:
    """Encode *value* as a TOML 1.0 basic string, preserving non-BMP Unicode."""
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def render_config(
    *,
    destination: str,
    extras: Sequence[str],
    regenerable: Sequence[str],
    unclassified: Sequence[str] = (),
) -> str:
    """Render a standalone ``.workspace-backup.toml`` document."""
    lines = [
        f"destination = {_toml_string(destination)}",
        f"keep = {DEFAULT_KEEP}",
        f"extras = {_format_string_list(extras)}",
        f"regenerable = {_format_string_list(regenerable)}",
        "claude_files = []",
        "home_files = []",
    ]
    if unclassified:
        lines.append("")
        lines.append("# Unclassified ignored paths (move into extras or regenerable):")
        for path in unclassified:
            lines.append(f"#   {_toml_string(path)}")
    return "\n".join(lines) + "\n"


def run_init(
    request: InitRequest,
    *,
    run: RunCmd,
    inp: "TextIO | None",
    out: TextIO,
) -> int:
    """Run ``--mode init``: discover ignored paths, classify, preview, and optionally write."""
    if request.dry_run and request.apply:
        raise Refused("--dry-run and --apply cannot be used together")
    try:
        ignored = list_ignored(request.workspace, run=run)
    except DriftError as exc:
        raise Refused(str(exc)) from exc
    interactive = inp is not None and inp.isatty()
    destination = _choose_destination(
        request, interactive=interactive, inp=inp, out=out
    )
    if interactive:
        assert inp is not None  # interactive implies inp is not None
        extras, regenerable = _classify_interactive(ignored, inp=inp, out=out)
        unclassified: tuple[str, ...] = ()
    else:
        extras, regenerable = (), ()
        unclassified = tuple(escape_glob_pattern(path) for path in ignored)
    rendered = render_config(
        destination=destination,
        extras=extras,
        regenerable=regenerable,
        unclassified=unclassified,
    )
    target = request.workspace / STANDALONE_CONFIG
    print(f"# Preview of {stdio_utf8.spell_unsafe(str(target))}:", file=out)
    out.write(rendered)
    return _finish_write(
        target,
        rendered,
        dry_run=request.dry_run,
        apply=request.apply,
        interactive=interactive,
        inp=inp,
        out=out,
    )


def _format_string_list(items: Sequence[str]) -> str:
    """Format *items* as a TOML array of quoted strings."""
    return "[" + ", ".join(_toml_string(item) for item in items) + "]"


def _validate_destination(raw: str, home: Path) -> str:
    """Ensure *raw* is a non-empty, NUL-free absolute or ``~/`` destination string."""
    if not raw or "\x00" in raw or not expand_home(raw, home).is_absolute():
        raise Refused(f"destination must be absolute or start with ~/, got {raw!r}")
    return raw


def _prompt_line(prompt: str, *, inp: TextIO, out: TextIO) -> str:
    """Write *prompt* to *out* and read one line from *inp*; raise Refused on EOF."""
    out.write(prompt)
    out.flush()
    line = inp.readline()
    if line == "":
        raise Refused("aborted: unexpected end of input")
    return line.strip()


def _choose_destination(
    request: InitRequest,
    *,
    interactive: bool,
    inp: "TextIO | None",
    out: TextIO,
) -> str:
    """Return the validated destination string from CLI flag, interactive prompt, or default."""
    if request.destination is not None:
        return _validate_destination(request.destination, request.home)
    if interactive:
        assert inp is not None  # interactive implies inp is not None
        answer = _prompt_line(
            f"Destination directory [{DEFAULT_DESTINATION}]: ", inp=inp, out=out
        )
        chosen = answer if answer else DEFAULT_DESTINATION
        return _validate_destination(chosen, request.home)
    return DEFAULT_DESTINATION


def _classify_interactive(
    ignored: Sequence[str], *, inp: TextIO, out: TextIO
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Prompt the user to classify each ignored path as extras, regenerable, or skip."""
    extras: list[str] = []
    regenerable: list[str] = []
    for path in ignored:
        shown = stdio_utf8.spell_unsafe(path)
        escaped = escape_glob_pattern(path)
        while True:
            answer = _prompt_line(
                f"Classify '{shown}' ([e]xtras / [r]egenerable / [s]kip) [r]: ",
                inp=inp,
                out=out,
            ).lower()
            if answer in _EXTRAS_CHOICES:
                extras.append(escaped)
                break
            if answer in _REGENERABLE_CHOICES:
                regenerable.append(escaped)
                break
            if answer in _SKIP_CHOICES:
                break
            print("Enter e (extras), r (regenerable), or s (skip).", file=out)
    return tuple(extras), tuple(regenerable)


def _finish_write(
    target: Path,
    rendered: str,
    *,
    dry_run: bool,
    apply: bool,
    interactive: bool,
    inp: "TextIO | None",
    out: TextIO,
) -> int:
    """Either preview only, confirm interactively, or write *target* atomically."""
    shown = stdio_utf8.spell_unsafe(str(target))
    if dry_run:
        print(f"Dry run: did not write {shown}", file=out)
        return EXIT_OK
    if apply:
        _write_config(target, rendered)
        print(f"Wrote {shown}", file=out)
        return EXIT_OK
    if interactive:
        assert inp is not None  # interactive implies inp is not None
        confirm = _prompt_line(f"Write {shown}? [y/N]: ", inp=inp, out=out).lower()
        if confirm in _YES_CHOICES:
            _write_config(target, rendered)
            print(f"Wrote {shown}", file=out)
        else:
            print(f"Did not write {shown}", file=out)
        return EXIT_OK
    print(f"Dry run: pass --apply to write {shown}", file=out)
    return EXIT_OK


def _write_config(target: Path, rendered: str) -> None:
    """Create *target* atomically with *rendered*, refusing if anything already exists."""
    try:
        atomic_write.create_bytes(
            target, rendered.encode("utf-8"), mode=PRIVATE_FILE_MODE
        )
    except FileExistsError as exc:
        shown = stdio_utf8.spell_unsafe(str(target))
        raise Refused(
            f"{shown} already exists; remove it first or edit it directly"
        ) from exc

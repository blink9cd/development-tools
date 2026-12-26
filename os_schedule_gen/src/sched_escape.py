r"""The escapes and refusals that keep a path a path in the systemd units and the cron line.

Private to os_schedule_gen: its builders and its command-line front end call these. It
also holds the launchd plist's entry helpers (``ASSOCIATED_KEY``, ``NO_APPS`` and
``associated_entry``), which sit beside the environment merge.

The escapes follow one rule set per format, because each consumer reads a different set of characters specially:
systemd's unit parser, its specifier and variable expansion, cron's ``%`` and ``sh``, and the
Windows command-line parser a Task Scheduler action's ``Arguments`` goes through.

An argument is written bare when :func:`is_bare_word` holds (a non-empty run of letters,
digits and ``_ . / : = + , @ -``), because no format here reads any of those specially, and
quoted otherwise. That is what keeps a trusted literal such as ``--mode run`` bare in every
format, while a caller's ``a b`` or ``$x`` is quoted like any path.

The one value no escape can save is ``WorkingDirectory=``: systemd takes the rest of that
line as the path, unquoted, so only ``%`` can be escaped there. Its unit-file parser joins a
line ending in an unescaped ``\`` to the next (``systemd.syntax(7)``), which would fold the
key below into the path, and it strips a value's surrounding whitespace; so a directory
ending in ``\``, or starting or ending in whitespace, is refused rather than written.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Callable, Final, Mapping, Optional, Sequence

#: The characters an argument may hold and still be written bare in every format: none of
#: them is whitespace, a quote, an escape, an expansion (``%``, ``$``, ``~``), a glob or an
#: ``sh`` operator. ASCII ranges spelled out, never ``\w``, which matches any letter.
_BARE_WORD = re.compile(r"[A-Za-z0-9_./:=+,@-]+")
#: Maximum length of a job name (fits well inside systemd, launchd, and filename limits).
MAX_JOB_NAME_LENGTH = 128
#: A job name: the systemd unit basename, the launchd label and every file name derived
#: from it. Nothing outside this set can be escaped in a unit name, so it is refused. The
#: first character is a letter or digit: a leading ``-`` reads as an option to every tool
#: handed the file name, a leading ``.`` hides the file, and ``.`` and ``..`` are not files.
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
#: Windows reserved device names that cannot be used as file stems.
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
#: Characters forbidden across scheduler artifacts: C0 controls except tab, DEL, C1
#: controls, Unicode bidi controls, lone surrogates, and XML 1.0 noncharacters.
_XML_CONTROL = re.compile(
    "[\x00-\x08\x0a-\x1f\x7f-\x9f"
    "\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069"
    "\ud800-\udfff\ufffe\uffff]"
)
#: The variable a builder's ``path_value`` sets, which no extra environment may set again.
_PATH_VARIABLE = "PATH"
#: A valid POSIX environment variable name (used by systemd, cron, and CLI --env).
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: No extra environment: read-only, so the default every call shares can never be changed.
NO_ENVIRONMENT: Mapping[str, str] = MappingProxyType({})
#: The plist key that names the app an agent belongs to. System Settings' Login Items
#: lists the agent under that app's row; an agent naming none is listed under the
#: developer name on its program's signing certificate.
ASSOCIATED_KEY: Final = "AssociatedBundleIdentifiers"
#: No app: the key is left out, so every plist written before the key existed is
#: unchanged byte for byte.
NO_APPS: Final[tuple[str, ...]] = ()


def associated_entry(apps: Sequence[str]) -> dict[str, list[str]]:
    """The plist entry naming `apps`, or no entry at all for none.

    Raises ValueError for a bare string/bytes (which would iterate character by
    character) or an id that is not a non-blank string, so a layout read wrong
    can never write a key that groups an agent under nothing.
    """
    if isinstance(apps, (str, bytes)):
        raise ValueError(
            f"apps must be a sequence of bundle ids, not {type(apps).__name__}: {apps!r}"
        )
    for app in apps:
        if not isinstance(app, str) or not app.strip():
            raise ValueError(
                f"an associated bundle id must be a non-blank string: {app!r}"
            )
        if _XML_CONTROL.search(app) is not None:
            raise ValueError(
                "an associated bundle id contains forbidden control characters"
            )
    return {ASSOCIATED_KEY: list(apps)} if apps else {}


def is_valid_job_name(name: str) -> bool:
    """True when *name* matches :data:`JOB_NAME` and is not a Windows reserved device name."""
    if JOB_NAME.fullmatch(name) is None:
        return False
    return name.split(".", 1)[0].upper() not in _WINDOWS_RESERVED_NAMES


def is_bare_word(word: str) -> bool:
    """True when *word* reads back unchanged unquoted in systemd, ``sh`` and Windows alike."""
    return _BARE_WORD.fullmatch(word) is not None


def refuse_bad_name(name: str, *, what: str) -> None:
    """Raise ValueError unless *name* is a valid job name; *what* names the field."""
    if not is_valid_job_name(name):
        raise ValueError(
            f"{what} must be letters, digits, '.', '_' or '-', starting with a letter "
            f"or digit (1..{MAX_JOB_NAME_LENGTH} chars, not a reserved Windows name): "
            f"{name!r}"
        )


def _named_values(
    python: str,
    script: Optional[str],
    args: "tuple[str, ...]",
    more: "dict[str, Optional[str]]",
) -> "dict[str, str]":
    """A command's values keyed as the builders spell them, each argument ``args[<i>]``.

    A None value is left out: there is nothing in it to refuse.
    """
    values = {"python": python, "script": script, **more}
    values.update({f"args[{index}]": word for index, word in enumerate(args)})
    return {name: value for name, value in values.items() if value is not None}


def refuse_command_breaks(
    python: str,
    script: Optional[str],
    args: "tuple[str, ...]",
    **more: Optional[str],
) -> None:
    """:func:`refuse_line_breaks` over a command and any *more* named values.

    A None value is skipped. Each value is named as the builders spell their keywords,
    each argument ``args[<i>]``, so a refusal names the keyword at fault.
    """
    refuse_line_breaks(**_named_values(python, script, args, more))


def refuse_xml_controls(**values: Optional[str]) -> None:
    """Raise ValueError, naming the field, for a value holding a Task XML control char."""
    for name, value in values.items():
        if value is not None and _XML_CONTROL.search(value) is not None:
            raise ValueError(
                f"{name} holds a control character a task cannot hold: {value!r}"
            )


def refuse_task_controls(
    python: str,
    script: Optional[str],
    args: "tuple[str, ...]",
    *,
    task_name: str,
    **more: Optional[str],
) -> None:
    """Raise ValueError, naming the keyword, for a Task XML value holding a control character.

    Named as :func:`refuse_command_breaks` names them. A tab is kept: XML holds it, and
    it is an ordinary argument character on a Windows command line. *task_name* is then
    held to its path shape by :func:`refuse_bad_task_name`.
    """
    refuse_xml_controls(
        **_named_values(python, script, args, {"task_name": task_name, **more})
    )
    refuse_bad_task_name(task_name)


def refuse_bad_task_name(task_name: str) -> None:
    r"""Raise ValueError unless *task_name* is a task path: ``\`` and job-name segments.

    Each segment between backslashes is held to :data:`JOB_NAME`, so a ``..`` segment, an
    empty one, a space, or markup is refused rather than handed to Task Scheduler, which
    reads the path as a folder tree. ``\Maintenance\WeeklySweep`` is one such path.
    """
    segments = task_name.split("\\")
    head, *parts = segments
    if head or not parts or not all(is_valid_job_name(part) for part in parts):
        raise ValueError(
            "task_name must be a backslash, then backslash-separated segments of letters, "
            f"digits, '.', '_' or '-', each starting with a letter or digit: {task_name!r}"
        )


def command_words(
    fixed: "tuple[Optional[str], ...]",
    args: "tuple[str, ...]",
    quote: "Callable[[str], str]",
    word: "Callable[[str], str]",
) -> "list[str]":
    """The command words: each present *fixed* value *quote*-d, then each of *args* *word*-ed.

    The fixed values (interpreter, script) are always quoted, as they always were; an
    argument is bare only when its format's *word* finds nothing in it to quote.
    """
    return [quote(value) for value in fixed if value is not None] + [
        word(arg) for arg in args
    ]


def launchd_environment(
    path_value: str, environment: Mapping[str, str]
) -> "dict[str, str]":
    """A plist's ``EnvironmentVariables``: ``PATH`` from *path_value*, then *environment*.

    An empty *path_value* writes no ``PATH``, matching the systemd ``Environment=`` line:
    an empty override would blank the search path rather than fall back to the inherited
    one. Raises ValueError for an *environment* naming PATH, which *path_value* alone sets.
    """
    if _PATH_VARIABLE in environment:
        raise ValueError("the agent's PATH is path_value's; environment may not set it")
    return {**({_PATH_VARIABLE: path_value} if path_value else {}), **environment}


def parse_env_pairs(pairs: Optional[Sequence[str]]) -> "dict[str, str] | str":
    """Parse repeatable ``KEY=VAL`` entries or return a refusal message."""
    env: dict[str, str] = {}
    for pair in pairs or ():
        key, sep, value = pair.partition("=")
        if not sep:
            return "--env must be KEY=VAL"
        if ENV_NAME.fullmatch(key) is None:
            return f"--env variable name is invalid: {key!r}"
        if key == _PATH_VARIABLE:
            return "--env may not set PATH; use --path-env instead"
        if key in env:
            return f"--env variable specified more than once: {key!r}"
        env[key] = value
    return env


def validated_environment(
    path_value: str,
    environment: Mapping[str, str],
    *,
    refuse_dyld: bool = False,
) -> "dict[str, str]":
    """Merge *path_value* and *environment*, refusing PATH, bad names, and controls."""
    refuse_line_breaks(path_value=path_value)
    merged = launchd_environment(path_value, environment)
    for key, value in environment.items():
        if ENV_NAME.fullmatch(key) is None:
            raise ValueError(f"environment variable name is invalid: {key!r}")
        if refuse_dyld and key.upper().startswith("DYLD_"):
            raise ValueError(
                f"environment variable {key!r} is not allowed in launchd plists"
            )
        if any(char in value for char in "\n\r\0") or _XML_CONTROL.search(value):
            raise ValueError(
                f"environment[{key!r}] contains forbidden control characters"
            )
    return merged


def _is_absolute_here_or_on_a_mac(path: str) -> bool:
    """Whether *path* is absolute to launchd, or on the host building the plist.

    So a Windows host may build one from its own paths, which only a test does, while a Mac
    or Linux host still refuses a drive path: launchd would read it as relative.
    """
    return PurePosixPath(path).is_absolute() or Path(path).is_absolute()


def validate_launchd_inputs(
    python: str,
    script: Optional[str],
    args: "tuple[str, ...]",
    working_directory: Optional[str],
    log_paths: "tuple[str, str] | None",
) -> None:
    """Validate launchd command, directory, and log paths against controls and relative paths."""
    refuse_command_breaks(python, script, args, working_directory=working_directory)
    if working_directory is not None:
        if not PurePosixPath(working_directory).is_absolute():
            raise ValueError(
                f"working_directory must be an absolute POSIX path: {working_directory!r}"
            )
    elif script is not None and not PurePosixPath(script).parent.is_absolute():
        raise ValueError(
            f"script parent directory must be an absolute POSIX path: {script!r}"
        )
    if log_paths is not None:
        refuse_line_breaks(stdout_log=log_paths[0], stderr_log=log_paths[1])
        for label, path in (("stdout", log_paths[0]), ("stderr", log_paths[1])):
            if not _is_absolute_here_or_on_a_mac(path):
                raise ValueError(f"log_paths ({label}) must be absolute: {path!r}")


def systemd_environment_lines(path_value: str, environment: Mapping[str, str]) -> str:
    """Zero or more ``Environment=...`` lines for a systemd ``[Service]`` section."""
    return "".join(
        f"Environment={systemd_quote(f'{key}={value}', exec_word=False)}\n"
        for key, value in validated_environment(path_value, environment).items()
    )


def cron_environment_prefix(path_value: str, environment: Mapping[str, str]) -> str:
    """Inline ``KEY="val" `` prefix for a crontab command line."""
    return "".join(
        f"{key}={cron_quote(value)} "
        for key, value in validated_environment(path_value, environment).items()
    )


def refuse_line_breaks(**values: str) -> None:
    """Raise ValueError for a value holding a line break, NUL, or forbidden control char."""
    for name, value in values.items():
        if any(char in value for char in "\n\r\0"):
            raise ValueError(f"{name} holds a line break or NUL: {value!r}")
        if _XML_CONTROL.search(value) is not None:
            raise ValueError(f"{name} contains forbidden control characters")


def systemd_quote(value: str, *, exec_word: bool) -> str:
    r"""*value* as one double-quoted systemd word that reads back as exactly *value*.

    ``\`` and ``"`` are backslash-escaped, so a value ending in ``\`` still ends its line
    with a quote. ``%`` is doubled: an unrecognized specifier makes systemd discard the
    whole ``Environment=`` assignment, so the unit installs, passes ``systemd-analyze
    verify``, and silently carries no PATH (real systemd accepts ``%%``). ``$`` is doubled
    only in an ``ExecStart=`` word (*exec_word*), the one field here that substitutes
    variables; ``Environment=`` gives ``$`` no meaning.
    """
    quoted = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return '"' + (quoted.replace("$", "$$") if exec_word else quoted) + '"'


def systemd_exec_word(word: str) -> str:
    """An ``ExecStart=`` argument: bare when :func:`is_bare_word` holds, else quoted."""
    return word if is_bare_word(word) else systemd_quote(word, exec_word=True)


def systemd_line_value(value: str, *, what: str) -> str:
    r"""A value systemd takes as the rest of its line, unquoted, with ``%`` doubled.

    Raises ValueError, naming *what*, for a value ending in ``\`` (it would join the next
    line) or starting or ending in whitespace (systemd strips it): no escape exists for
    either in an unquoted value.
    """
    if value.endswith("\\") or value != value.strip():
        raise ValueError(
            f"{what} must not end in a backslash or start or end in whitespace: {value!r}"
        )
    return value.replace("%", "%%")


def systemd_directory(directory: str, *, what: str) -> str:
    """A ``WorkingDirectory=`` value: absolute, then as :func:`systemd_line_value`.

    systemd reads a leading ``~`` as the user's home and a leading ``-`` as "ignore if
    missing", so only a directory starting with ``/`` means what it says.
    """
    if not directory.startswith("/"):
        raise ValueError(f"{what} must be an absolute directory: {directory!r}")
    return systemd_line_value(directory, what=what)


def systemd_work_dir(script: str) -> str:
    r"""The ``WorkingDirectory=`` value for *script*: its POSIX parent, ``%`` doubled.

    Raises ValueError when that directory is not absolute (systemd reads a leading ``~``
    as the user's home and a leading ``-`` as "ignore if missing"), or ends in ``\`` or
    starts or ends in whitespace, which systemd would read as a different path or as the
    next line's key (module docstring). ``PurePosixPath``, not ``Path``: the unit describes its Linux target, never
    the host generating it.
    """
    return systemd_directory(
        str(PurePosixPath(script).parent), what="WorkingDirectory="
    )


def cron_quote(value: str) -> str:
    r"""*value* as one double-quoted ``sh`` word, with crontab(5)'s backslash before each ``%``.

    Inside double quotes ``sh`` still reads ``$``, a backtick, ``"`` and ``\``, so each gets
    a backslash; a value ending in ``\`` therefore still ends its word with a quote. Not
    ``shlex.quote``: cron keeps a backslash before anything but ``%``, so a ``\%`` inside
    single quotes could not survive it.
    """
    quoted = "".join("\\" + char if char in '\\"$`' else char for char in value)
    return '"' + quoted.replace("%", "\\%") + '"'


def cron_word(word: str) -> str:
    """A cron command argument: bare when :func:`is_bare_word` holds, else quoted."""
    return word if is_bare_word(word) else cron_quote(word)


def windows_quote(word: str) -> str:
    r"""*word* as one double-quoted Windows command-line argument (``CommandLineToArgvW``).

    Backslashes are literal except before a ``"``: so a run of them before an embedded
    ``"`` is doubled and the quote backslash-escaped, and a run at the end is doubled so
    the closing quote stays a quote. ``"`` is never written as ``""``, which runtimes
    disagree on.
    """
    out, backslashes = ['"'], 0
    for char in word:
        if char == "\\":
            backslashes += 1
            continue
        if char == '"':
            out.append("\\" * (2 * backslashes + 1) + '"')
        else:
            out.append("\\" * backslashes + char)
        backslashes = 0
    out.append("\\" * (2 * backslashes) + '"')
    return "".join(out)


def windows_word(word: str) -> str:
    """A Windows command-line argument: bare when :func:`is_bare_word` holds, else quoted."""
    return word if is_bare_word(word) else windows_quote(word)


_CLI_LINE_BREAKS = ("\n", "\r", "\0")
_OPTION_FOR_KEYWORD = (
    ("working_directory", "--working-directory"),
    ("description", "--description"),
    ("path_value", "--path-env"),
    ("python", "--program"),
    ("args", "--arg"),
)


def cli_input_refusal(
    *,
    program: str,
    description: Optional[str],
    working_directory: Optional[str],
    path_env: Optional[str],
    log_dir: Optional[str],
    args: Sequence[str],
    env: Sequence[str],
) -> Optional[str]:
    """Validate CLI option values for emptiness, line breaks/NUL, and relative dirs."""
    if not program or not program.strip():
        return "--program must not be empty"
    values = (
        [
            ("--program", program),
            ("--description", description),
            ("--working-directory", working_directory),
            ("--path-env", path_env),
            ("--log-dir", log_dir),
        ]
        + [("--arg", word) for word in args]
        + [("--env", pair) for pair in env]
    )
    for option, value in values:
        if value is not None and any(char in value for char in _CLI_LINE_BREAKS):
            if option == "--env":
                return "--env holds a line break or NUL"
            return f"{option} holds a line break or NUL: {value!r}"
    if working_directory is not None and not (
        PurePosixPath(working_directory).is_absolute()
        or PureWindowsPath(working_directory).is_absolute()
    ):
        return f"--working-directory must be an absolute path: {working_directory!r}"
    if log_dir is not None and not PurePosixPath(log_dir).is_absolute():
        return f"--log-dir must be an absolute path: {log_dir!r}"
    return None


def with_cli_option(message: str) -> str:
    """Replace a builder ValueError's leading keyword name with its CLI option."""
    for keyword, option in _OPTION_FOR_KEYWORD:
        if message.startswith(keyword):
            return f"{option} ({keyword}){message[len(keyword) :]}"
    return message

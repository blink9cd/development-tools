"""Which given options a mode's row does not consume, read from the parser itself.

The CLI refuses such an option rather than ignoring it (see the entry script's docstring);
this module only finds them, so the table of rows stays beside the handlers it describes.
"""

from __future__ import annotations

import argparse

#: Parser dests no row names: --help exits while parsing, and --mode selects the row.
UNCHECKED_DESTS = frozenset({"help", "mode"})


def unconsumed_options(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    consumed: "frozenset[str]",
) -> list[str]:
    """Each option given a value other than its default whose dest *consumed* lacks.

    Compared with the default rather than tracked as "given", so an explicit value equal to
    the default, which changes nothing, passes.
    """
    return [
        action.option_strings[0]
        for action in _checkable_actions(parser)
        if action.dest not in consumed
        and getattr(args, action.dest) != parser.get_default(action.dest)
    ]


def _checkable_actions(parser: argparse.ArgumentParser) -> list[argparse.Action]:
    """Every option *parser* defines but the unchecked ones, read from the parser itself.

    Read rather than listed, so an option added later is checked too, and refused by every
    row until one names it. argparse offers no public list of a parser's actions;
    ``_actions`` is where every ``add_argument`` has put them since argparse joined the
    standard library.
    """
    return [action for action in parser._actions if action.dest not in UNCHECKED_DESTS]


def build_epilog(companion_doc: str, logs_shown: object) -> str:
    """The CLI's --help epilog, parameterized by its runtime companion doc and log path."""
    return (
        "Prerequisites: macOS; git on PATH; a .workspace-backup.toml at the primary checkout "
        "root or a [tool.workspace_backup] table in the nearest pyproject.toml at or above it "
        "(--mode init scaffolds .workspace-backup.toml), naming a destination whose parent "
        "folder exists (for iCloud Drive: signed in, with Drive turned on); --mode verify with "
        "--destination needs neither git nor that config. Without --repo, the repository "
        "backed up is the checkout this script sits in. "
        "Run order: (0) --mode init to scaffold .workspace-backup.toml; "
        "(1) --mode run --dry-run prints the plan and writes nothing; (2) --mode "
        "install loads the daily agent, its script in a primary checkout or, with --repo, "
        "anywhere outside a linked worktree; loading it starts a run "
        "unless today already has a complete snapshot; (3) --mode status, once that run has "
        "finished; (4) before a restore, --mode verify --snapshot on the machine that took it. "
        "Only a launchd-started run that takes a snapshot shows launchd can run the backup, "
        "and one that fails says why in its error log under "
        f"{logs_shown}. There is one agent per account: installing for another repository "
        "replaces it. --mode uninstall removes the agent and keeps every snapshot and all "
        "recorded state. Each option's help names the modes that use it; any other mode refuses "
        "it rather than ignoring it. "
        "Exit codes: 0 = done, as asked. 1 = needs attention: the run, status or verify "
        "found a problem, which is printed. 2 = could not run or judge. 75 = status ran out "
        "of time, and nothing else is wrong. "
        f"{companion_doc}, beside this script, lists what each mode exits 1 and 2 for, and "
        "every problem status reports."
    )

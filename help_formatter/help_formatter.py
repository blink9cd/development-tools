#!/usr/bin/env python3
"""Own one shared ``--help`` formatter for argparse CLIs.

Why this exists
---------------
A CLI's ``--help`` should show each optional argument's default, derived from the live
``default=`` rather than hardcoded into ``help=`` text that drifts.
``argparse.ArgumentDefaultsHelpFormatter`` does that, but on CPython < 3.13 it also
stamps a misleading ``(default: None)`` onto *required* options, which have no default a
caller could ever rely on. The documented workaround is a subclass whose
``_get_help_string`` returns ``action.help`` unchanged for a required action; this module
keeps it in one place rather than a copy per CLI, so a change to the workaround is one edit.

The version trap this module is really about
--------------------------------------------
The bug is fixed upstream, and an interpreter newer than the fix hides it. Measured on
3.14: the stock formatter already returns ``action.help`` unchanged for a required action,
with either ``default=None`` or a real default. So on 3.13 and later this shim is a no-op,
and any test that asserts on rendered ``--help`` output passes just as well with the
override deleted.

It is still needed wherever the code must also run below 3.13, where the bug is unfixed. The
shim earns its keep only on those older interpreters, which is precisely why it must be
pinned by a test that does not depend on the local interpreter's behavior. See
``test_help_formatter.py``: the required-option contract is asserted against a stand-in
for old argparse, not against CPython's current output.

Entry point assumptions
-----------------------
Importers bind one class as their parser's ``formatter_class`` and nothing else:
:class:`ReqAwareDefaultsFormatter`; :class:`RawNoneHidingFormatter`, for a CLI whose
epilog is laid out by hand and whose ``None`` defaults mean "not given"; or
:class:`UnsetHidingFormatter`, for a prose epilog and ``None`` or empty-list defaults that
mean the same.

Wrapping at hyphens
-------------------
argparse wraps help with ``textwrap``'s default ``break_on_hyphens=True``, so a narrow
``--help`` prints ``seed-top-`` on one line and ``up`` on the next, and a name copied out of
it does not run. :class:`ReqAwareDefaultsFormatter`, and so every class here, wraps option
help and fills the description and epilog at whitespace only: it hands the text to
argparse's own wrapping with each hyphen replaced by a stand-in character textwrap never
breaks at, and puts the hyphens back afterward, so stdlib changes to wrapping (3.15's
color-aware ``_split_lines``) still apply. A method on that shared base
precedes ``RawDescriptionHelpFormatter`` and ``RawTextHelpFormatter`` in the MRO of any
class composing it with them (:class:`RawNoneHidingFormatter`, and importers' own
compositions), so each override hands off to the next class in the MRO whenever the
formatter is one of those raw kinds, and a hand-laid epilog or help text stays as written.
Usage lines need nothing, because argparse wraps them by whole option groups, never inside
one.

The module is pure (no I/O, no filesystem access, no config), so it has no
dependencies and cannot fail at import time.
"""

from __future__ import annotations

import argparse

# Stand-ins for "-" while argparse wraps. textwrap breaks a word only at a hyphen or an
# em dash spelled "--", both ASCII "-", and never at another non-whitespace character, so
# a stand-in holds the word whole while keeping its width (one character each). The first
# is U+2011 NON-BREAKING HYPHEN; the second, a private-use character, covers text that
# already holds the first. ANSI color sequences contain no "-", so none is disturbed.
_HYPHEN_PLACEHOLDERS = ("\u2011", "\ue000")


def _pick_placeholder(text: str) -> str | None:
    """Return a hyphen stand-in absent from *text*, or ``None`` if it holds them all.

    A stand-in already in the text would be turned into a hyphen on the way back. With
    none free, the caller wraps as argparse does, hyphen breaks included.
    """
    for candidate in _HYPHEN_PLACEHOLDERS:
        if candidate not in text:
            return candidate
    return None


class ReqAwareDefaultsFormatter(argparse.ArgumentDefaultsHelpFormatter):
    """Show optionals' defaults in ``--help``; drop the bogus one on required options.

    Behaves identically to its base class on CPython >= 3.13, where the required-option
    bug is already fixed; the override is what keeps ``--help`` honest on interpreters
    below 3.13.
    """

    def _get_help_string(self, action: argparse.Action) -> str | None:
        """Return *action*'s help text, suppressing the default note when required.

        A required option cannot fall back to its default, so advertising one is
        actively misleading. Everything else delegates, keeping the base class's
        ``SUPPRESS`` handling and its ``%(default)s`` interpolation intact.
        """
        if action.required:
            return action.help
        return super()._get_help_string(action)

    def _split_lines(self, text: str, width: int) -> list[str]:
        """Wrap option help to *width* as argparse does, but never at a hyphen.

        Delegates to argparse with each hyphen held as a stand-in character, so only the
        break points change and the stdlib's own handling (whitespace collapse, 3.15's
        color-aware wrapping) is inherited. A formatter composed with
        ``RawTextHelpFormatter`` keeps that class's raw lines.
        """
        if isinstance(self, argparse.RawTextHelpFormatter):
            return super()._split_lines(text, width)
        placeholder = _pick_placeholder(text)
        if placeholder is None:
            return super()._split_lines(text, width)
        lines = super()._split_lines(text.replace("-", placeholder), width)
        return [line.replace(placeholder, "-") for line in lines]

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        """Fill the description or epilog as argparse does, but never at a hyphen.

        Delegates the same way as :meth:`_split_lines`. A formatter composed with
        ``RawDescriptionHelpFormatter`` (or its raw-text subclass) keeps that class's
        line breaks; see the module docstring.
        """
        if isinstance(self, argparse.RawDescriptionHelpFormatter):
            return super()._fill_text(text, width, indent)
        placeholder = _pick_placeholder(text)
        if placeholder is None:
            return super()._fill_text(text, width, indent)
        filled = super()._fill_text(text.replace("-", placeholder), width, indent)
        return filled.replace(placeholder, "-")


class RawNoneHidingFormatter(
    ReqAwareDefaultsFormatter, argparse.RawDescriptionHelpFormatter
):
    """Show real defaults; hide them for required options and a ``None`` default.

    Also keeps the description's and epilog's line breaks, for an epilog that lays out
    prerequisites or exit codes as a table. Both bases define the wrap methods, and the
    shared base's overrides hand off to the raw class, so its line breaks win. A default
    of ``None`` is no value a person could type, so it is not shown: each such option's
    help should say instead what leaving it out means.
    """

    def _get_help_string(self, action: argparse.Action) -> str | None:
        """Return *action*'s help, with its default appended unless that is ``None``.

        A non-``None`` default delegates, so the required-option override still applies.
        """
        if action.default is None:
            return action.help
        return super()._get_help_string(action)


class UnsetHidingFormatter(ReqAwareDefaultsFormatter):
    """Show real defaults; hide them for required options and for an unset default.

    The non-raw counterpart of :class:`RawNoneHidingFormatter`, for a CLI whose epilog is
    prose argparse may rewrap. "Unset" means ``None`` or an empty list or tuple: the first is
    what an option left out holds, and the second is what an ``append`` or ``extend`` option
    holds before any value is given. Neither is a value a person could type, so
    ``(default: None)`` and ``(default: [])`` would say nothing true; each such option's help
    should say instead what leaving it out means. An empty string is still shown, because
    ``--flag ''`` can be typed.
    """

    def _get_help_string(self, action: argparse.Action) -> str | None:
        """Return *action*'s help, with its default appended unless that default is unset.

        A set default delegates, so the required-option override still applies.
        """
        default = action.default
        if default is None or (isinstance(default, (list, tuple)) and not default):
            return action.help
        return super()._get_help_string(action)

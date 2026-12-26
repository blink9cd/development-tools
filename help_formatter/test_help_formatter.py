#!/usr/bin/env python3
"""Branch-complete tests for the shared ``--help`` formatter.

Why these tests do not assert on ``format_help()`` for the required-option case
-----------------------------------------------------------------------------
The shim exists for CPython < 3.13, which stamps a misleading ``(default: None)`` onto
*required* options. That bug is fixed upstream, so on any interpreter newer than the fix
the stock ``ArgumentDefaultsHelpFormatter`` already behaves exactly like the shim.
Measured: for a required action with either ``default=None`` or ``default=7``, the stock
hook returns ``action.help`` unchanged, identical to the shim's output.

A rendering test of the required case is therefore vacuous on such an interpreter: it
passes with the override deleted. (It was written that way first and confirmed to pass
against a no-op stub, which is why it is not written that way now.)

So the required-option contract is pinned against :class:`_LegacyDefaultsBase`, a
stand-in that appends the default note *unconditionally*, the way old argparse did. That
tests the shim's own logic rather than CPython's, and it stays meaningful on every
interpreter, including the interpreters below 3.13 the shim is actually for, which the
test run may never use.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import help_formatter

_DEFAULT_NOTE = " (default: %(default)s)"


class _LegacyDefaultsBase(argparse.ArgumentDefaultsHelpFormatter):
    """Stands in for argparse < 3.13: appends the default note to every action.

    Only the required-option branch differs between old and new argparse, so
    reproducing the old unconditional append is enough to make the shim's override
    observable on a modern interpreter.
    """

    def _get_help_string(self, action: argparse.Action) -> str | None:
        return (action.help or "") + _DEFAULT_NOTE


class _ShimOverLegacy(help_formatter.ReqAwareDefaultsFormatter, _LegacyDefaultsBase):
    """The shim layered over the legacy base, so ``super()`` resolves to the latter."""


def _action(*, required: bool, default: object = None) -> argparse.Action:
    """One parser action with the requested required/default shape."""
    parser = argparse.ArgumentParser(prog="demo")
    return parser.add_argument(
        "--flag", required=required, default=default, help="Help text."
    )


class LegacyInterceptTests(unittest.TestCase):
    """The load-bearing contract: strip the note on required, delegate otherwise."""

    def setUp(self) -> None:
        self.formatter = _ShimOverLegacy(prog="demo")

    def test_required_action_loses_the_legacy_default_note(self) -> None:
        rendered = self.formatter._get_help_string(_action(required=True))
        self.assertEqual(rendered, "Help text.")

    def test_required_action_with_a_real_default_also_loses_it(self) -> None:
        # A required option can carry a default (it is unreachable, but argparse
        # allows it); the note is misleading there for the same reason.
        rendered = self.formatter._get_help_string(_action(required=True, default=7))
        self.assertEqual(rendered, "Help text.")

    def test_optional_action_keeps_the_delegated_note(self) -> None:
        rendered = self.formatter._get_help_string(_action(required=False, default=7))
        self.assertEqual(rendered, "Help text." + _DEFAULT_NOTE)

    def test_help_is_passed_through_unchanged_when_absent(self) -> None:
        parser = argparse.ArgumentParser(prog="demo")
        action = parser.add_argument("--flag", required=True)
        self.assertIsNone(self.formatter._get_help_string(action))


class RenderedOutputTests(unittest.TestCase):
    """Real ``format_help()`` behavior, on whatever interpreter is running.

    These document the observable end result. They are deliberately not the pin for
    the required case; see the module docstring.
    """

    def test_optional_shows_its_live_default(self) -> None:
        parser = argparse.ArgumentParser(
            prog="demo", formatter_class=help_formatter.ReqAwareDefaultsFormatter
        )
        parser.add_argument("--depth", default=99, help="How deep to walk.")
        # Derived from default=, never hardcoded into help=, so changing one moves --help.
        self.assertIn("default: 99", parser.format_help())

    def test_required_option_never_shows_a_default(self) -> None:
        parser = argparse.ArgumentParser(
            prog="demo", formatter_class=help_formatter.ReqAwareDefaultsFormatter
        )
        parser.add_argument("--path", required=True, help="Target to check.")
        self.assertNotIn("default:", parser.format_help())

    def test_suppressed_default_stays_suppressed(self) -> None:
        parser = argparse.ArgumentParser(
            prog="demo", formatter_class=help_formatter.ReqAwareDefaultsFormatter
        )
        parser.add_argument("--quiet", default=argparse.SUPPRESS, help="Be quiet.")
        self.assertNotIn("default:", parser.format_help())


class _RawShimOverLegacy(help_formatter.RawNoneHidingFormatter, _LegacyDefaultsBase):
    """The raw, None-hiding shim over the legacy base, so its required case is observable."""


class RawNoneHidingLegacyTests(unittest.TestCase):
    """The None-hiding formatter's own logic, pinned against the legacy stand-in."""

    def setUp(self) -> None:
        self.formatter = _RawShimOverLegacy(prog="demo")

    def test_a_none_default_is_never_shown(self) -> None:
        # None is no value a person could type, so the note would say nothing true.
        rendered = self.formatter._get_help_string(_action(required=False))
        self.assertEqual(rendered, "Help text.")

    def test_a_required_option_with_a_real_default_loses_the_note(self) -> None:
        # Not None, so only the inherited required-option override can strip it.
        rendered = self.formatter._get_help_string(_action(required=True, default=7))
        self.assertEqual(rendered, "Help text.")

    def test_a_real_default_on_an_optional_keeps_the_note(self) -> None:
        rendered = self.formatter._get_help_string(_action(required=False, default=7))
        self.assertEqual(rendered, "Help text." + _DEFAULT_NOTE)


class RawNoneHidingRenderedTests(unittest.TestCase):
    """``format_help()`` under the None-hiding formatter, on the running interpreter."""

    def _parser(
        self, description: str | None = None, epilog: str | None = None
    ) -> argparse.ArgumentParser:
        return argparse.ArgumentParser(
            prog="demo",
            description=description,
            epilog=epilog,
            formatter_class=help_formatter.RawNoneHidingFormatter,
        )

    def test_a_real_default_is_shown(self) -> None:
        parser = self._parser()
        parser.add_argument("--depth", default=99, help="How deep to walk.")
        self.assertIn("(default: 99)", parser.format_help())

    def test_a_none_default_is_not_shown(self) -> None:
        parser = self._parser()
        parser.add_argument("--model", help="Leave out to use the first found.")
        self.assertNotIn("default:", parser.format_help())

    def test_the_epilog_and_description_keep_their_line_breaks(self) -> None:
        epilog = "exit codes:\n  0  done\n  1  a file failed"
        parser = self._parser(description="first line\n  second line", epilog=epilog)
        rendered = parser.format_help()
        self.assertIn(epilog, rendered)
        self.assertIn("first line\n  second line", rendered)


class _UnsetShimOverLegacy(help_formatter.UnsetHidingFormatter, _LegacyDefaultsBase):
    """The unset-hiding shim over the legacy base, so its required case is observable."""


class UnsetHidingLegacyTests(unittest.TestCase):
    """The unset-hiding formatter's own logic, pinned against the legacy stand-in."""

    def setUp(self) -> None:
        self.formatter = _UnsetShimOverLegacy(prog="demo")

    def test_a_none_default_is_never_shown(self) -> None:
        rendered = self.formatter._get_help_string(_action(required=False))
        self.assertEqual(rendered, "Help text.")

    def test_an_empty_list_default_is_never_shown(self) -> None:
        # An append/extend option's [] means "none given", which no one can type either.
        rendered = self.formatter._get_help_string(_action(required=False, default=[]))
        self.assertEqual(rendered, "Help text.")

    def test_an_empty_tuple_default_is_never_shown(self) -> None:
        rendered = self.formatter._get_help_string(_action(required=False, default=()))
        self.assertEqual(rendered, "Help text.")

    def test_a_non_empty_list_default_keeps_the_note(self) -> None:
        rendered = self.formatter._get_help_string(
            _action(required=False, default=["a"])
        )
        self.assertEqual(rendered, "Help text." + _DEFAULT_NOTE)

    def test_an_empty_string_default_keeps_the_note(self) -> None:
        # "" is a value a person can type (--flag ''), unlike None or an empty list.
        rendered = self.formatter._get_help_string(_action(required=False, default=""))
        self.assertEqual(rendered, "Help text." + _DEFAULT_NOTE)

    def test_a_required_option_with_a_real_default_loses_the_note(self) -> None:
        rendered = self.formatter._get_help_string(_action(required=True, default=7))
        self.assertEqual(rendered, "Help text.")


class UnsetHidingRenderedTests(unittest.TestCase):
    """``format_help()`` under the unset-hiding formatter, on the running interpreter."""

    def _parser(self, epilog: str | None = None) -> argparse.ArgumentParser:
        return argparse.ArgumentParser(
            prog="demo",
            epilog=epilog,
            formatter_class=help_formatter.UnsetHidingFormatter,
        )

    def test_unset_defaults_are_not_shown_and_a_real_one_is(self) -> None:
        parser = self._parser()
        parser.add_argument("--model", help="Leave out to use the first found.")
        parser.add_argument("--skip", action="append", default=[], help="Skip one.")
        parser.add_argument("--depth", default=99, help="How deep to walk.")
        rendered = parser.format_help()
        self.assertNotIn("default: None", rendered)
        self.assertNotIn("default: []", rendered)
        self.assertIn("(default: 99)", rendered)

    def test_the_epilog_is_rewrapped_not_kept_raw(self) -> None:
        # The non-raw counterpart of RawNoneHidingFormatter: a prose epilog is filled.
        parser = self._parser(epilog="one\ntwo")
        self.assertIn("one two", parser.format_help())


# Hyphenated names long enough that a narrow help column must wrap around them.
_HYPHENATED = ("harness-recheck", "seed-top-up", "cold-promote", "positive-control")
_HYPHENATED_PROSE = " ".join(f"run {name} then" for name in _HYPHENATED)
# A line that ends in a letter or digit followed by a hyphen split a word in two.
_SPLIT_WORD = re.compile(r"[A-Za-z0-9]-$", re.MULTILINE)
_NARROW_COLUMNS = "40"
_FORMATTERS: tuple[type[argparse.HelpFormatter], ...] = (
    help_formatter.ReqAwareDefaultsFormatter,
    help_formatter.RawNoneHidingFormatter,
    help_formatter.UnsetHidingFormatter,
)


class _ReqAwareOverRawDescription(
    help_formatter.ReqAwareDefaultsFormatter, argparse.RawDescriptionHelpFormatter
):
    """An importer's own raw composition, as tools in the tree spell it."""


class _ReqAwareOverRawText(
    help_formatter.ReqAwareDefaultsFormatter, argparse.RawTextHelpFormatter
):
    """A raw-text composition: option help, too, must keep its hand-laid lines."""


def _render_narrow(parser: argparse.ArgumentParser) -> str:
    """Render *parser*'s help at a narrow terminal width, which argparse reads from COLUMNS."""
    with mock.patch.dict(os.environ, {"COLUMNS": _NARROW_COLUMNS}):
        return parser.format_help()


class HyphenWrapTests(unittest.TestCase):
    """A wrapped line never ends on a hyphen inside a word, under every formatter.

    argparse's own wrapping uses ``textwrap`` with ``break_on_hyphens=True``, which prints
    ``seed-top-`` on one line and ``up`` on the next, so a name copied out of ``--help``
    does not run.
    """

    def _parser(
        self, cls: type[argparse.HelpFormatter], epilog: str | None = None
    ) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="demo",
            description=_HYPHENATED_PROSE,
            epilog=epilog,
            formatter_class=cls,
        )
        parser.add_argument("--mode", default="cold-trial", help=_HYPHENATED_PROSE)
        parser.add_argument("--input-dir", help=_HYPHENATED_PROSE)
        return parser

    def test_option_help_keeps_hyphenated_names_whole(self) -> None:
        for cls in _FORMATTERS:
            with self.subTest(formatter=cls.__name__):
                rendered = _render_narrow(self._parser(cls))
                self.assertIsNone(_SPLIT_WORD.search(rendered), rendered)
                for name in _HYPHENATED:
                    self.assertIn(name, rendered)

    def test_a_prose_epilog_keeps_hyphenated_names_whole(self) -> None:
        cls = help_formatter.UnsetHidingFormatter
        rendered = _render_narrow(self._parser(cls, epilog=_HYPHENATED_PROSE))
        self.assertIsNone(_SPLIT_WORD.search(rendered), rendered)
        # The epilog is still filled as prose, just never at a hyphen.
        self.assertIn("run harness-recheck then", rendered)

    def test_help_text_whitespace_is_still_collapsed(self) -> None:
        for cls in _FORMATTERS:
            with self.subTest(formatter=cls.__name__):
                parser = argparse.ArgumentParser(prog="demo", formatter_class=cls)
                parser.add_argument("--flag", help="  one\n   two  ")
                self.assertIn("one two", parser.format_help())

    def test_a_raw_epilog_is_not_rewrapped(self) -> None:
        # A hand-laid epilog wider than the column must reach the output untouched: a
        # _fill_text override on the shared base would precede RawDescriptionHelpFormatter
        # in RawNoneHidingFormatter's MRO and refill it.
        epilog = f"prerequisites:\n  {_HYPHENATED_PROSE}\n  next line"
        for cls in (help_formatter.RawNoneHidingFormatter, _ReqAwareOverRawDescription):
            with self.subTest(formatter=cls.__name__):
                parser = self._parser(cls, epilog=epilog)
                self.assertIn(epilog, _render_narrow(parser))

    def test_raw_text_option_help_is_not_rewrapped(self) -> None:
        parser = argparse.ArgumentParser(
            prog="demo", formatter_class=_ReqAwareOverRawText
        )
        parser.add_argument(
            "--flag", help="line one is long, harness-recheck\nline two"
        )
        rendered = _render_narrow(parser)
        self.assertIn("line one is long, harness-recheck\n", rendered)
        self.assertIn("line two", rendered)


# An SGR color sequence, the only escape argparse's themes emit.
_SGR = re.compile(r"\x1b\[[0-9;]*m")
_RED = "\x1b[31m"
_RESET = "\x1b[0m"


class _ColorAwareSplitLines(argparse.HelpFormatter):
    """A stand-in for CPython 3.15's color-aware ``_split_lines`` (gh-142035).

    3.15 wraps the decolored text, so color codes never count toward the width, then
    puts the colors back word by word. Placing this class below the shared formatter in
    an MRO checks that the formatter's wrapping hands off to whatever the stdlib does,
    on every interpreter, instead of reimplementing an older version of it.
    """

    @staticmethod
    def _strip_colors(text: str) -> str:
        """Strip SGR color codes, as 3.15's themed ``_decolor`` does.

        Not named ``_decolor``: 3.14's ``__init__`` sets an instance attribute of that
        name (identity when color is off), which would shadow a method here.
        """
        return _SGR.sub("", text)

    def _split_lines(self, text: str, width: int) -> list[str]:
        """Wrap the decolored text, then reapply each word's colors."""
        import textwrap

        text = self._whitespace_matcher.sub(" ", text).strip()
        plain = self._strip_colors(text)
        if plain == text:
            return textwrap.wrap(text, width)
        colored_words = text.split()
        lines = []
        start = 0
        for plain_line in textwrap.wrap(plain, width):
            end = start + len(plain_line.split())
            lines.append(" ".join(colored_words[start:end]))
            start = end
        return lines


class _ReqAwareOverColor(
    help_formatter.ReqAwareDefaultsFormatter, _ColorAwareSplitLines
):
    """The shared base over a color-aware stdlib, as on 3.15."""


class _DefaultsOverColor(argparse.ArgumentDefaultsHelpFormatter, _ColorAwareSplitLines):
    """The stock defaults formatter over the same color-aware stand-in."""


class ColorAwareWrapTests(unittest.TestCase):
    """Colored help wraps by its visible width and never splits a color sequence."""

    def _render(self, cls: type[argparse.HelpFormatter], help_text: str) -> str:
        parser = argparse.ArgumentParser(prog="demo", formatter_class=cls)
        parser.add_argument("--mode", help=help_text)
        return _render_narrow(parser)

    def test_colored_help_breaks_where_the_uncolored_help_does(self) -> None:
        colored = " ".join(f"run {_RED}{name}{_RESET} then" for name in _HYPHENATED)
        rendered = self._render(_ReqAwareOverColor, colored)
        for line in rendered.splitlines():
            self.assertNotIn("\x1b", _SGR.sub("", line), rendered)
        plain = self._render(_ReqAwareOverColor, _HYPHENATED_PROSE)
        self.assertEqual(_SGR.sub("", rendered), plain)
        self.assertIsNone(_SPLIT_WORD.search(plain), plain)

    def test_colored_prose_without_hyphens_matches_the_stdlib(self) -> None:
        colored = " ".join(f"{_RED}w{n}{_RESET}" for n in range(30))
        self.assertEqual(
            self._render(_ReqAwareOverColor, colored),
            self._render(_DefaultsOverColor, colored),
        )


class PlainProseTests(unittest.TestCase):
    """Text without a hyphen renders byte for byte as the stock formatter renders it."""

    def test_prose_without_hyphens_is_byte_identical(self) -> None:
        prose = " ".join(f"word number {n} of the prose" for n in range(10))
        rendered = {}
        for cls in (
            help_formatter.ReqAwareDefaultsFormatter,
            argparse.ArgumentDefaultsHelpFormatter,
        ):
            parser = argparse.ArgumentParser(
                prog="demo", description=prose, epilog=prose, formatter_class=cls
            )
            parser.add_argument("--flag", help=prose)
            rendered[cls] = _render_narrow(parser)
        self.assertEqual(
            rendered[help_formatter.ReqAwareDefaultsFormatter],
            rendered[argparse.ArgumentDefaultsHelpFormatter],
        )


class PlaceholderTests(unittest.TestCase):
    """Hyphens are held whole by a stand-in character the text does not already use."""

    def _render(self, text: str) -> str:
        parser = argparse.ArgumentParser(
            prog="demo",
            epilog=text,
            formatter_class=help_formatter.ReqAwareDefaultsFormatter,
        )
        parser.add_argument("--flag", help=text)
        return _render_narrow(parser)

    def test_text_already_holding_the_first_placeholder_keeps_it_and_its_hyphens(
        self,
    ) -> None:
        text = f"{_HYPHENATED_PROSE} keep\u2011this"
        rendered = self._render(text)
        self.assertIsNone(_SPLIT_WORD.search(rendered), rendered)
        self.assertIn("keep\u2011this", rendered)
        self.assertIn("run harness-recheck then", rendered)

    def test_text_holding_every_placeholder_falls_back_to_the_stdlib(self) -> None:
        text = f"{_HYPHENATED_PROSE} \u2011 \ue000"
        parser = argparse.ArgumentParser(
            prog="demo",
            epilog=text,
            formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        )
        parser.add_argument("--flag", help=text)
        self.assertEqual(self._render(text), _render_narrow(parser))


class ExportTests(unittest.TestCase):
    """The public names are what importers bind to, so pin their shapes."""

    def test_is_an_argparse_defaults_formatter(self) -> None:
        self.assertTrue(
            issubclass(
                help_formatter.ReqAwareDefaultsFormatter,
                argparse.ArgumentDefaultsHelpFormatter,
            )
        )

    def test_the_raw_formatter_composes_both_bases(self) -> None:
        cls = help_formatter.RawNoneHidingFormatter
        self.assertTrue(issubclass(cls, help_formatter.ReqAwareDefaultsFormatter))
        self.assertTrue(issubclass(cls, argparse.RawDescriptionHelpFormatter))

    def test_the_unset_hiding_formatter_is_not_raw(self) -> None:
        cls = help_formatter.UnsetHidingFormatter
        self.assertTrue(issubclass(cls, help_formatter.ReqAwareDefaultsFormatter))
        self.assertFalse(issubclass(cls, argparse.RawDescriptionHelpFormatter))


if __name__ == "__main__":
    unittest.main()

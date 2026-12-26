# help_formatter.py

One shared `--help` formatter for argparse CLIs: optionals show their live default, and
required options do not show a bogus one.

## Why it exists

A CLI's `--help` should show each optional argument's default, derived from the live
`default=` rather than hardcoded into `help=` text that drifts.
`argparse.ArgumentDefaultsHelpFormatter` does exactly that, but on CPython < 3.13 it also
stamps a misleading `(default: None)` onto *required* options, which have no default a
caller could ever use. The documented workaround is a subclass overriding
`_get_help_string`. This module is that subclass, kept in one place rather than copied into
each CLI, so a change to the workaround is one edit instead of one per copy.

## The version trap: read this before writing a test

The upstream bug is fixed, and an interpreter newer than the fix hides it. Measured on
CPython 3.14, the *stock* formatter already returns `action.help` unchanged for a required
action, whether its default is `None` or a real value:

| Action | Stock `_get_help_string` on 3.14 |
| --- | --- |
| `required=True, default=None` | `'H'` |
| `required=True, default=7` | `'H'` |
| `required=False, default=7` | `'H (default: %(default)s)'` |

So on 3.13 and later this shim is a no-op, and a test asserting on rendered `--help` output
for the required case passes with the override deleted. That was confirmed empirically: the
first version of this suite was written that way and went green against a stub that
inherited unchanged.

It is still needed wherever the code must also run below 3.13, where the bug is unfixed. The shim
therefore earns its keep only on those older interpreters, which is why
`test_help_formatter.py` pins the required-option contract against `_LegacyDefaultsBase` (a
stand-in that appends the note unconditionally, the way old argparse did) instead of against
CPython's current output.

Corollary: a compatibility shim for a *fixed* upstream bug cannot be behaviorally tested
on the fixed runtime. Its tests must target the shim's own contract, or they are vacuous at
100% coverage.

## Usage

```python
import help_formatter

parser = argparse.ArgumentParser(
    formatter_class=help_formatter.ReqAwareDefaultsFormatter,
)
```

Importers reach it by putting this module's folder on `sys.path`, the same way they reach any
other sibling helper.

## Public surface

| Name | Meaning |
| --- | --- |
| `ReqAwareDefaultsFormatter` | `argparse.ArgumentDefaultsHelpFormatter` subclass; suppresses the default note on required actions and delegates otherwise (preserving `SUPPRESS` handling and `%(default)s` interpolation). |
| `RawNoneHidingFormatter` | `ReqAwareDefaultsFormatter` composed with `argparse.RawDescriptionHelpFormatter`; shows real defaults, hides them for required options and for a `None` default, and keeps the description's and epilog's line breaks. |
| `UnsetHidingFormatter` | `ReqAwareDefaultsFormatter` subclass; shows real defaults, hides them for required options and for an unset default (`None`, or an empty list or tuple), and rewraps the epilog as prose. |

`RawNoneHidingFormatter` is for a CLI whose epilog is laid out by hand (a prerequisites
list, an exit-code table) and whose `None` defaults mean "not given". `None` is no value a
person could type, so `(default: None)` would say nothing true; such an option's help
should say instead what leaving it out means. Both bases define the wrap methods, and the
shared base's overrides hand off to the raw class, so the hand-laid line breaks win; a
non-`None` default still passes through the required-option
override. Its tests pin the `None` and required-option logic against the same legacy
stand-in as the base class, and check the kept line breaks through `format_help()` on the
running interpreter.

`UnsetHidingFormatter` is the non-raw counterpart, for a CLI whose epilog is prose that
argparse may rewrap. It also hides an empty list or tuple default, which is what an
`append` or `extend` option holds before any value is given: `(default: [])` says no more
than `(default: None)` does. An empty string is still shown, because `--flag ''` can be
typed. Its tests pin the same logic against the legacy stand-in, and check through
`format_help()` that the unset notes are gone and the epilog is rewrapped.

## Wrapping never splits a word at a hyphen

argparse wraps help with `textwrap` and its default `break_on_hyphens=True`, so at 80
columns a tool's `--help` printed names split mid-word (`seed-top-` on one line, `up` on the
next), and a name copied out of it did not run. `ReqAwareDefaultsFormatter` overrides
`_split_lines` (option help) and `_fill_text` (description and epilog) to wrap at whitespace
only, so every class here inherits the fix.

Each override still delegates to argparse rather than reimplementing it: it replaces every
`-` with a stand-in character, U+2011 NON-BREAKING HYPHEN, calls the stdlib method, and puts
the hyphens back in what it returns. textwrap breaks a word only at an ASCII `-` (a hyphen,
or an em dash spelled `--`), never at another non-whitespace character, and the stand-in is
one character wide, so the line breaks are exactly those of `break_on_hyphens=False` while
everything else argparse does is inherited: its whitespace collapse and indentation, and
on 3.15 its color-aware `_split_lines` (gh-142035), which wraps the decolored text so ANSI
color codes neither count toward the width nor get split across lines. An earlier version
called `textwrap.wrap` itself and lost that. Color codes hold no `-`, so the swap never
touches one. Text that already holds U+2011 uses a private-use character instead; text
holding both is wrapped as argparse does, hyphen breaks included, so neither character is
ever turned into a hyphen. Prose without a hyphen renders byte for byte as under
`ArgumentDefaultsHelpFormatter`.

A method on the shared base precedes `RawDescriptionHelpFormatter` in the MRO of any class
that composes the two, `RawNoneHidingFormatter` and importers' own compositions alike, and a
plain override there would refill a hand-laid epilog. So `_fill_text` hands off to the next
class in the MRO when the formatter is a `RawDescriptionHelpFormatter`, and `_split_lines`
does the same for a `RawTextHelpFormatter`. The tests pin both: help at a narrow width never
ends a line on a hyphen inside a word under each class, and a raw epilog or raw option help
reaches the output unchanged. A stand-in for 3.15's color-aware `_split_lines`, placed
below the shared base in a test class's MRO, checks on every interpreter that colored help
breaks where the uncolored help does and no line splits a color sequence.

Usage lines need no override: argparse wraps them by whole option groups
(`[--input-dir INPUT_DIR]`), never inside one. A single word longer than the help column is
still broken, as before, since keeping it whole would overrun the terminal.

## Notes

- The module is pure (no I/O, no filesystem access, no config), so it has no dependencies
  and cannot fail at import time.
- It ships no `samples/`: there is no input-to-output transform to run by hand, so it is a
  shared library rather than a tool.

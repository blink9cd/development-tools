"""Grouped suite: ``spell_unsafe``, a name a terminal would act on, made visible.

A name or message the tool did not write can hold an escape sequence (a clipboard write,
a hyperlink, a cursor move) that drives the terminal it is printed to, or a direction
override that makes it read as another name. ``spell_unsafe`` prints each such character
as a visible escape and leaves every other character as it is. Unlike ``printable``, it
is about what a terminal *does* with a character, not whether UTF-8 can encode it.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import stdio_utf8  # noqa: E402 - import follows the sys.path bootstrap above

# A deterministic Hypothesis run, held in the profile so an exploring campaign runner
# can apply its own settings (see test_escaping.py).
settings.register_profile(
    "deterministic",
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("deterministic")

#: Every code point the function must escape, written out here rather than imported,
#: so the test is a second statement of the set and not the subject read back.
_CONTROLS = (*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0))
_LAYOUT = (
    0x061C,
    0x200E,
    0x200F,
    *range(0x202A, 0x202F),
    *range(0x2066, 0x206A),
    0x2028,
    0x2029,
)
_INVISIBLE_CF_LATIN1 = (0x00AD,)
_INVISIBLE_CF_BMP = (
    0x200B,
    *range(0x2060, 0x2065),
    *range(0x206A, 0x2070),
    0xFEFF,
)
_INVISIBLE_CF_TAGS = tuple(range(0xE0000, 0xE0080))
_UNSAFE = frozenset(
    map(
        chr,
        (
            *_CONTROLS,
            *_LAYOUT,
            *_INVISIBLE_CF_LATIN1,
            *_INVISIBLE_CF_BMP,
            *_INVISIBLE_CF_TAGS,
        ),
    )
)

#: A clipboard-writing OSC 52 sequence, then a newline that would forge a second line.
_HOSTILE = "01 \x1b]52;c;aGk=\x07\nBell.mp3"
_HOSTILE_SHOWN = "01 \\x1b]52;c;aGk=\\x07\\x0aBell.mp3"

#: Text with at least one unsafe character, placed by construction: a random draw over
#: all of Unicode would meet one too rarely to exercise the escape.
_ANY_TEXT = st.text(st.characters(exclude_categories=()), max_size=8)
_TEXT_WITH_UNSAFE = st.tuples(
    _ANY_TEXT, st.sampled_from(sorted(_UNSAFE)), _ANY_TEXT
).map("".join)


class TestSpellUnsafe(unittest.TestCase):
    """Each control and layout character prints as an escape; nothing else changes."""

    def test_each_control_character_prints_as_two_hex_digits(self) -> None:
        """C0 (tab and newline among them), DEL, and C1: ``\\xNN``, never ``\\t``."""
        cases = {
            "\x00": "\\x00",
            "\t": "\\x09",
            "\n": "\\x0a",
            "\r": "\\x0d",
            "\x1b": "\\x1b",
            "\x1f": "\\x1f",
            "\x7f": "\\x7f",
            "\x80": "\\x80",
            "\x85": "\\x85",
            "\x9b": "\\x9b",
            "\x9f": "\\x9f",
        }
        for raw, shown in cases.items():
            with self.subTest(code=ord(raw)):
                self.assertEqual(stdio_utf8.spell_unsafe(f"a{raw}b"), f"a{shown}b")

    def test_each_direction_or_separator_mark_prints_as_four_hex_digits(self) -> None:
        """Four lowercase hex digits, never an uppercase or a short form."""
        for code in (*_LAYOUT, *_INVISIBLE_CF_BMP):
            with self.subTest(code=hex(code)):
                shown = stdio_utf8.spell_unsafe(f"a{chr(code)}b")
                self.assertEqual(shown, f"a\\u{code:04x}b")

    def test_soft_hyphen_and_tag_characters_print_escaped(self) -> None:
        """Soft hyphen prints as ``\\xad``; supplementary tags print as ``\\U000e00XX``."""
        self.assertEqual(stdio_utf8.spell_unsafe("a\u00adb"), "a\\xadb")
        for code in _INVISIBLE_CF_TAGS:
            with self.subTest(code=hex(code)):
                shown = stdio_utf8.spell_unsafe(f"a{chr(code)}b")
                self.assertEqual(shown, f"a\\U{code:08x}b")

    def test_joiners_are_left_intact(self) -> None:
        """ZWNJ (U+200C) and ZWJ (U+200D) stay intact for emoji and script shaping."""
        text = "a\u200cb\u200dc"
        self.assertEqual(stdio_utf8.spell_unsafe(text), text)

    def test_the_whole_set_and_nothing_beside_it(self) -> None:
        """Every code point up to U+206F is escaped exactly when it is in the set."""
        for code in range(0x2070):
            char = chr(code)
            with self.subTest(code=hex(code)):
                changed = stdio_utf8.spell_unsafe(char) != char
                self.assertEqual(changed, char in _UNSAFE)

    def test_a_hostile_name_prints_escaped(self) -> None:
        """A clipboard write and a forged line break, both made visible."""
        self.assertEqual(stdio_utf8.spell_unsafe(_HOSTILE), _HOSTILE_SHOWN)

    def test_a_right_to_left_override_prints_escaped(self) -> None:
        """``01 <U+202E>gpj.mp3`` displays as an image's name; the escape shows it."""
        self.assertEqual(
            stdio_utf8.spell_unsafe("01 \u202egpj.mp3"), "01 \\u202egpj.mp3"
        )

    def test_every_other_character_prints_as_it_is(self) -> None:
        """Accents, CJK, emoji, a no-break space, and a backslash are left alone."""
        text = " ~\xa0é灯台🌊 café \\x1b"
        self.assertEqual(stdio_utf8.spell_unsafe(text), text)

    def test_a_lone_surrogate_is_not_this_function_s_concern(self) -> None:
        """That is ``printable``'s job; the two compose rather than overlap."""
        self.assertEqual(stdio_utf8.spell_unsafe("x\udcff"), "x\udcff")

    def test_escaping_twice_changes_nothing_more(self) -> None:
        """A backslash is not escaped, so the result is a fixed point."""
        once = stdio_utf8.spell_unsafe(_HOSTILE)
        self.assertEqual(stdio_utf8.spell_unsafe(once), once)

    @given(st.text(st.characters(exclude_characters=_UNSAFE)))
    def test_safe_text_passes_through_unchanged(self, text: str) -> None:
        """Text with no character in the set comes back exactly as it went in."""
        self.assertEqual(stdio_utf8.spell_unsafe(text), text)

    @given(_TEXT_WITH_UNSAFE)
    def test_fuzz_spell_unsafe(self, text: str) -> None:
        """Any text holding one: no unsafe character survives, and the result is a fixed point."""
        result = stdio_utf8.spell_unsafe(text)
        self.assertNotEqual(result, text)
        self.assertFalse(_UNSAFE.intersection(result))
        self.assertEqual(stdio_utf8.spell_unsafe(result), result)


if __name__ == "__main__":
    unittest.main()

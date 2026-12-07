"""The LWCR classifier: which code requirement launchd pinned a loaded agent's program to.

Each fixture under ``lwcr_prints/`` is a ``launchctl print`` built to the real format (tab
depths, the ``"<key>" =>`` lines, the cdhash value's odd rendering), trimmed to the fields
around the block, with a fake uid, ``$HOME`` tokens and a fake team id. The two
``cdhash_under_*`` fixtures nest the cdhash under an operator; how launchctl renders that
nesting is modeled on its other arrays, not captured, and the classifier reads only the
``"<key>" =>`` lines, at any depth, so it does not lean on the modeled part.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import _launchd_fixtures  # noqa: F401 - imported for its sys.path bootstrap
import launchd_agent
from launchd_agent import AgentState, LwcrKey, ServicePrint

_PRINTS = Path(__file__).resolve().parent / "lwcr_prints"


def _print(name: str) -> str:
    """One captured-shape print fixture, by file stem."""
    return (_PRINTS / f"{name}.txt").read_text(encoding="utf-8")


class LwcrKeyTest(unittest.TestCase):
    """One class per fixture, and the block's edges read exactly."""

    def test_each_fixture_class(self) -> None:
        cases = {
            "no_lwcr": LwcrKey.NONE,
            "cdhash": LwcrKey.CDHASH,
            "signing_identity": LwcrKey.SIGNING_IDENTITY,
            "other_keys": LwcrKey.OTHER,
            "unterminated": LwcrKey.OTHER,
            "cdhash_and_signing": LwcrKey.CDHASH,
            "cdhash_under_and": LwcrKey.CDHASH,
            "cdhash_under_or": LwcrKey.OTHER,
        }
        for name, expected in cases.items():
            with self.subTest(fixture=name):
                self.assertIs(launchd_agent.lwcr_key(_print(name)), expected)

    def test_an_or_or_not_anywhere_keeps_a_nested_cdhash_from_counting(self) -> None:
        # Another branch of an $or may hold without the cdhash, and a $not inverts it, so
        # an $and beside either is not enough: never a false CDHASH.
        branch = "\t\t\t\t1 => {\n"
        for operator in ("$or", "$not"):
            with self.subTest(operator=operator):
                added = f'{branch}\t\t\t\t\t"{operator}" => 1\n'
                text = _print("cdhash_under_and").replace(branch, added)
                self.assertIs(launchd_agent.lwcr_key(text), LwcrKey.OTHER)

    def test_enum_values(self) -> None:
        self.assertEqual(
            [key.value for key in LwcrKey],
            ["none", "cdhash", "signing-identity", "other"],
        )

    def test_empty_print_has_no_block(self) -> None:
        self.assertIs(launchd_agent.lwcr_key(""), LwcrKey.NONE)

    def test_a_nested_lwcr_line_is_not_the_block(self) -> None:
        text = '\tsub = {\n\t\tLWCR = {\n\t\t\t"cdhash" => 1\n\t\t}\n\t}\n'
        self.assertIs(launchd_agent.lwcr_key(text), LwcrKey.NONE)

    def test_block_without_reqs_is_other(self) -> None:
        self.assertIs(
            launchd_agent.lwcr_key('\tLWCR = {\n\t\t"vers" => 1\n\t}\n'), LwcrKey.OTHER
        )

    def test_keys_count_only_three_tabs_deep_under_reqs(self) -> None:
        # A cdhash key four tabs deep, or one outside reqs, is not a requirement key.
        text = (
            '\tLWCR = {\n\t\t"reqs" => {\n\t\t\t"signing-identifier" => "x"\n'
            '\t\t\t\t"cdhash" => 1\n\t\t}\n\t\t"other" => {\n\t\t\t"cdhash" => 1\n'
            "\t\t}\n\t}\n"
        )
        self.assertIs(launchd_agent.lwcr_key(text), LwcrKey.OTHER)

    def test_only_the_first_block_is_read(self) -> None:
        text = _print("signing_identity") + _print("cdhash")
        self.assertIs(launchd_agent.lwcr_key(text), LwcrKey.SIGNING_IDENTITY)

    def test_team_identifier_alone_is_other(self) -> None:
        text = '\tLWCR = {\n\t\t"reqs" => {\n\t\t\t"team-identifier" => "TEAMID0000"\n\t\t}\n\t}\n'
        self.assertIs(launchd_agent.lwcr_key(text), LwcrKey.OTHER)


class LwcrNeedsAttentionTest(unittest.TestCase):
    """Only a loaded agent with a cdhash LWCR needs attention."""

    def test_loaded_reading_by_class(self) -> None:
        cases = {
            "cdhash": True,
            "cdhash_and_signing": True,
            "cdhash_under_and": True,
            "cdhash_under_or": False,
            "signing_identity": False,
            "other_keys": False,
            "unterminated": False,
            "no_lwcr": False,
        }
        for name, expected in cases.items():
            with self.subTest(fixture=name):
                reading = ServicePrint(AgentState.LOADED, _print(name), "")
                self.assertIs(launchd_agent.lwcr_needs_attention(reading), expected)

    def test_unknown_and_absent_never(self) -> None:
        # Even a reading carrying a cdhash print is ignored when it is not LOADED.
        for state in (AgentState.UNKNOWN, AgentState.ABSENT):
            with self.subTest(state=state):
                reading = ServicePrint(state, _print("cdhash"), "why")
                self.assertFalse(launchd_agent.lwcr_needs_attention(reading))

    def test_reason_text(self) -> None:
        self.assertEqual(
            launchd_agent.LWCR_CDHASH_REASON,
            "launchd keys this agent's LWCR on its program's cdhash, so the next "
            "interpreter upgrade kills its next launch",
        )


if __name__ == "__main__":
    unittest.main()

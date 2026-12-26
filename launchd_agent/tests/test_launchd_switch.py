"""Grouped suite: switching an agent off and on, reading the switch, and the daily time.

``launchctl disable`` and ``enable`` write launchd's own override record, which outlives a
login, so the switch is read back from ``print-disabled`` rather than taken from the verb's
exit. Every launchctl call is answered by the scripted fake; nothing reaches the host.
"""

from __future__ import annotations

import plistlib
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import launchd_agent
from _launchd_fixtures import (
    ABSENT,
    BOOTOUT,
    DISABLE,
    ENABLE,
    LABEL,
    LOADED,
    OK,
    PRINT,
    PRINT_DISABLED,
    UID,
    FakeLaunchctl,
    disabled_listing,
)

# A deterministic Hypothesis run, registered at import: deadline=None and too_slow
# suppressed, because a wall-clock deadline measures machine load, not the parser.
settings.register_profile(
    "deterministic",
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("deterministic")


class ParseDisabledTest(unittest.TestCase):
    """The override listing's entries, in either spelling launchd has printed."""

    def test_reads_both_spellings_launchd_has_used(self) -> None:
        text = '\t"a" => disabled\n\t"b" => enabled\n\t"c" => true\n\t"d" => false\n'
        self.assertEqual(
            {"a": True, "b": False, "c": True, "d": False},
            launchd_agent.parse_disabled(text),
        )

    def test_ignores_lines_that_are_not_entries(self) -> None:
        self.assertEqual({}, launchd_agent.parse_disabled("disabled services = {\n}\n"))

    def test_skips_an_unrecognized_word(self) -> None:
        self.assertEqual({}, launchd_agent.parse_disabled('\t"a" => maybe\n'))

    @given(st.text())
    def test_fuzz_parse_disabled(self, text: str) -> None:
        found = launchd_agent.parse_disabled(text)
        self.assertTrue(all(isinstance(value, bool) for value in found.values()))


class IsDisabledTest(unittest.TestCase):
    """One print-disabled read, which must succeed."""

    def test_true_when_listed_disabled(self) -> None:
        fake = FakeLaunchctl(self).expect(PRINT_DISABLED, disabled_listing("disabled"))
        self.assertTrue(launchd_agent.is_disabled(fake.ctl(), LABEL))

    def test_false_when_unlisted(self) -> None:
        fake = FakeLaunchctl(self).expect(
            PRINT_DISABLED, (0, "disabled services = {\n}\n", "")
        )
        self.assertFalse(launchd_agent.is_disabled(fake.ctl(), LABEL))

    def test_raises_when_launchctl_fails(self) -> None:
        fake = FakeLaunchctl(self).expect(PRINT_DISABLED, (1, "", "boom\n"))
        with self.assertRaises(launchd_agent.LaunchdError):
            launchd_agent.is_disabled(fake.ctl(), LABEL)

    def test_raises_when_launchctl_times_out(self) -> None:
        timeout = subprocess.TimeoutExpired(PRINT_DISABLED, 1.0)
        fake = FakeLaunchctl(self).expect(PRINT_DISABLED, timeout)
        with self.assertRaises(launchd_agent.LaunchdError):
            launchd_agent.is_disabled(fake.ctl(), LABEL)

    def test_raises_on_unrecognized_state_for_queried_label(self) -> None:
        fake = FakeLaunchctl(self).expect(PRINT_DISABLED, disabled_listing("maybe"))
        with self.assertRaisesRegex(launchd_agent.LaunchdError, "unrecognized"):
            launchd_agent.is_disabled(fake.ctl(), LABEL)

    def test_refuses_a_bad_label_before_launchctl_runs(self) -> None:
        fake = FakeLaunchctl(self)
        with self.assertRaises(ValueError):
            launchd_agent.is_disabled(fake.ctl(), "a/b")
        self.assertEqual([], fake.calls)


class DisableAgentTest(unittest.TestCase):
    """disable, then bootout and wait absent unless told not to, then read it back."""

    def test_disables_then_unloads_then_confirms(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(DISABLE, OK)
            .expect(BOOTOUT, OK)
            .expect(PRINT, ABSENT)
            .expect(PRINT_DISABLED, disabled_listing("disabled"))
        )
        launchd_agent.disable_agent(fake.ctl(), label=LABEL, deadline_s=1.0)
        self.assertEqual([DISABLE, BOOTOUT, PRINT, PRINT_DISABLED], fake.calls)

    def test_without_unload_only_disables(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(DISABLE, OK)
            .expect(PRINT_DISABLED, disabled_listing("disabled"))
        )
        launchd_agent.disable_agent(fake.ctl(), label=LABEL, unload=False)
        self.assertEqual([DISABLE, PRINT_DISABLED], fake.calls)

    def test_polls_until_the_disable_reads_back(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(DISABLE, OK)
            .expect(PRINT_DISABLED, disabled_listing("enabled"))
            .expect(PRINT_DISABLED, disabled_listing("disabled"))
        )
        launchd_agent.disable_agent(
            fake.ctl(), label=LABEL, unload=False, deadline_s=1.0
        )
        self.assertEqual([launchd_agent.POLL_S], fake.sleeps)

    def test_raises_when_the_disable_did_not_take_by_the_deadline(self) -> None:
        # Reads at 0, 0.5 and 1.0 s of fake time; the third is at the deadline.
        fake = FakeLaunchctl(self).expect(DISABLE, OK)
        for _ in range(3):
            fake.expect(PRINT_DISABLED, disabled_listing("enabled"))
        with self.assertRaisesRegex(launchd_agent.LaunchdError, "still reads enabled"):
            launchd_agent.disable_agent(
                fake.ctl(), label=LABEL, unload=False, deadline_s=1.0
            )
        self.assertEqual([launchd_agent.POLL_S] * 2, fake.sleeps)

    def test_raises_when_disable_fails(self) -> None:
        fake = FakeLaunchctl(self).expect(DISABLE, (5, "", "nope\n"))
        with self.assertRaises(launchd_agent.LaunchdError):
            launchd_agent.disable_agent(fake.ctl(), label=LABEL)
        self.assertEqual([DISABLE], fake.calls)

    def test_raises_when_disable_times_out(self) -> None:
        timeout = subprocess.TimeoutExpired(DISABLE, 1.0)
        fake = FakeLaunchctl(self).expect(DISABLE, timeout)
        with self.assertRaises(launchd_agent.LaunchdError):
            launchd_agent.disable_agent(fake.ctl(), label=LABEL)


class EnableAgentTest(unittest.TestCase):
    """enable, bootstrap unless loaded, wait loaded, then read the switch back."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.plist_path = Path(folder.name) / f"{LABEL}.plist"
        self.plist_path.write_bytes(b"<plist/>")
        self.bootstrap = [
            launchd_agent.LAUNCHCTL,
            "bootstrap",
            f"gui/{UID}",
            str(self.plist_path),
        ]

    def test_enables_bootstraps_and_confirms(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(ENABLE, OK)
            .expect(PRINT, ABSENT)
            .expect(self.bootstrap, OK)
            .expect(PRINT, LOADED)
            .expect(PRINT_DISABLED, disabled_listing("enabled"))
        )
        launchd_agent.enable_agent(
            fake.ctl(), label=LABEL, plist_path=self.plist_path, deadline_s=1.0
        )
        self.assertEqual(
            [ENABLE, PRINT, self.bootstrap, PRINT, PRINT_DISABLED], fake.calls
        )

    def test_skips_bootstrap_when_already_loaded(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(ENABLE, OK)
            .expect(PRINT, LOADED)
            .expect(PRINT_DISABLED, disabled_listing("enabled"))
        )
        launchd_agent.enable_agent(fake.ctl(), label=LABEL, plist_path=self.plist_path)
        self.assertNotIn(self.bootstrap, fake.calls)

    def test_polls_until_the_enable_reads_back(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(ENABLE, OK)
            .expect(PRINT, LOADED)
            .expect(PRINT_DISABLED, disabled_listing("disabled"))
            .expect(PRINT_DISABLED, disabled_listing("enabled"))
        )
        launchd_agent.enable_agent(
            fake.ctl(), label=LABEL, plist_path=self.plist_path, deadline_s=1.0
        )
        self.assertEqual([launchd_agent.POLL_S], fake.sleeps)

    def test_raises_when_the_enable_did_not_take_by_the_deadline(self) -> None:
        fake = FakeLaunchctl(self).expect(ENABLE, OK).expect(PRINT, LOADED)
        fake.expect(PRINT_DISABLED, disabled_listing("disabled"))
        with self.assertRaisesRegex(launchd_agent.LaunchdError, "still reads disabled"):
            launchd_agent.enable_agent(
                fake.ctl(), label=LABEL, plist_path=self.plist_path, deadline_s=0.0
            )
        self.assertEqual([], fake.sleeps)

    def test_refuses_a_missing_plist(self) -> None:
        self.plist_path.unlink()
        fake = FakeLaunchctl(self)
        with self.assertRaises(launchd_agent.LaunchdError):
            launchd_agent.enable_agent(
                fake.ctl(), label=LABEL, plist_path=self.plist_path
            )
        self.assertEqual([], fake.calls)

    def test_refuses_a_symlinked_plist(self) -> None:
        target = self.plist_path.with_name("real.plist")
        self.plist_path.replace(target)
        self.plist_path.symlink_to(target)
        fake = FakeLaunchctl(self)
        with self.assertRaises(launchd_agent.LaunchdError):
            launchd_agent.enable_agent(
                fake.ctl(), label=LABEL, plist_path=self.plist_path
            )
        self.assertEqual([], fake.calls)

    def test_raises_on_unknown_state_without_bootstrapping(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(ENABLE, OK)
            .expect(PRINT, (5, "", "Input/output error\n"))
        )
        with self.assertRaisesRegex(launchd_agent.LaunchdError, "unknown"):
            launchd_agent.enable_agent(
                fake.ctl(), label=LABEL, plist_path=self.plist_path, deadline_s=1.0
            )
        self.assertEqual([ENABLE, PRINT], fake.calls)

    def test_attaches_bootstrap_failure_when_wait_for_loaded_fails(self) -> None:
        fake = (
            FakeLaunchctl(self)
            .expect(ENABLE, OK)
            .expect(PRINT, ABSENT)
            .expect(
                self.bootstrap, (5, "", "Bootstrap failed: 5: Input/output error\n")
            )
            .expect(PRINT, ABSENT)
        )
        with self.assertRaisesRegex(
            launchd_agent.LaunchdError,
            r"still absent after 0 s; launchctl bootstrap failed \(exit 5\): "
            r"Bootstrap failed: 5: Input/output error",
        ):
            launchd_agent.enable_agent(
                fake.ctl(), label=LABEL, plist_path=self.plist_path, deadline_s=0.0
            )


class DailyAtTest(unittest.TestCase):
    """A config's ``"HH:MM"`` as the plist's StartCalendarInterval."""

    def test_parses_hour_and_minute(self) -> None:
        self.assertEqual(
            {"Hour": 6, "Minute": 5}, launchd_agent.parse_daily_at("06:05")
        )

    def test_parses_the_edges_of_the_day(self) -> None:
        self.assertEqual(
            {"Hour": 0, "Minute": 0}, launchd_agent.parse_daily_at("00:00")
        )
        self.assertEqual(
            {"Hour": 23, "Minute": 59}, launchd_agent.parse_daily_at("23:59")
        )

    def test_refuses_malformed_values(self) -> None:
        for text in ("6:5", "24:00", "12:60", "noon", "", "12:00 ", "12:00\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                launchd_agent.parse_daily_at(text)


class InstalledPlistTest(unittest.TestCase):
    """The installed plist, read back; None when nothing is installed."""

    def test_reads_an_installed_plist_and_none_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.plist"
            self.assertIsNone(launchd_agent.installed_plist(path))
            path.write_bytes(plistlib.dumps({"Label": LABEL}))
            self.assertEqual({"Label": LABEL}, launchd_agent.installed_plist(path))

    def test_none_when_the_plist_is_not_a_dictionary(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.plist"
            path.write_bytes(plistlib.dumps(["not", "a", "dict"]))
            self.assertIsNone(launchd_agent.installed_plist(path))

    def test_a_corrupt_plist_is_a_launchd_error(self) -> None:
        # An unrecognized format, then XML that never closes: plistlib raises a different
        # exception for each, and both must reach a caller as one LaunchdError.
        for body in (b"not a plist", b"<?xml version='1.0'?><plist><dict>"):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "a.plist"
                path.write_bytes(body)
                with self.assertRaisesRegex(launchd_agent.LaunchdError, "unreadable"):
                    launchd_agent.installed_plist(path)

    def test_corrupt_xml_that_escapes_plistlib_s_own_error_is_a_launchd_error(
        self,
    ) -> None:
        # Each body below raises past InvalidFileException from today's plistlib: a value
        # no number holds (ValueError), a close with nothing open (IndexError), and a date
        # its pattern does not match (AttributeError).
        head = b'<?xml version="1.0"?><plist version="1.0">'
        bodies = (
            b"<real>not a number</real>",
            b"<key>k</key><string>s</string></array>",
            b"<date>not a date</date>",
        )
        for body in bodies:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "a.plist"
                path.write_bytes(head + body + b"</plist>")
                with self.assertRaisesRegex(launchd_agent.LaunchdError, "unreadable"):
                    launchd_agent.installed_plist(path)

    def test_an_unknown_xml_encoding_is_a_launchd_error(self) -> None:
        # expat raises LookupError, not its own error, for an encoding Python does not
        # know, and plistlib lets it through unwrapped.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.plist"
            path.write_bytes(b'<?xml version="1.0" encoding="nope"?><plist/>')
            with self.assertRaisesRegex(launchd_agent.LaunchdError, "unreadable"):
                launchd_agent.installed_plist(path)

    def test_a_corrupt_binary_plist_s_raw_errors_are_a_launchd_error(self) -> None:
        # An older plistlib let a corrupt binary plist's own errors through unwrapped;
        # today's wraps them, so the parser is stood in for to raise each one.
        errors = (
            struct.error("unpack requires a buffer of 8 bytes"),
            ValueError("offset out of range"),
            OverflowError("date value out of range"),
            RecursionError("maximum recursion depth exceeded"),
            KeyError(7),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "a.plist"
                    path.write_bytes(b"bplist00")
                    with (
                        mock.patch.object(
                            launchd_agent.plistlib, "loads", side_effect=error
                        ),
                        self.assertRaisesRegex(
                            launchd_agent.LaunchdError, "unreadable"
                        ) as caught,
                    ):
                        launchd_agent.installed_plist(path)
                self.assertIs(caught.exception.__cause__, error)

    def test_refuses_a_symlinked_plist(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "real.plist"
            target.write_bytes(plistlib.dumps({"Label": LABEL}))
            link = Path(folder) / "link.plist"
            link.symlink_to(target)
            with self.assertRaisesRegex(launchd_agent.LaunchdError, "unreadable"):
                launchd_agent.installed_plist(link)

    def test_refuses_an_oversized_plist(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "big.plist"
            path.write_bytes(b"a" * (launchd_agent._MAX_PLIST_BYTES + 1))
            with self.assertRaisesRegex(launchd_agent.LaunchdError, "unreadable"):
                launchd_agent.installed_plist(path)


if __name__ == "__main__":
    unittest.main()

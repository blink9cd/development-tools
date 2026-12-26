#!/usr/bin/env python3
"""The ``render_task_xml`` keywords that tune its ``Settings`` block.

``priority`` and ``restart_on_failure`` exist so a long-running caller (a tray app) can
run at normal priority and come back after a crash. Both default to what every existing
caller already gets, so the golden pin below holds a default call byte for byte: adding
the keywords must not change what an already-installed machine re-registers.

The structural tests parse the rendered string with the standard-library parser. That
is safe here because the only input is the string the code under test just produced.
"""

from __future__ import annotations

import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any

import os_schedule_gen as sa

_NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"

# A default render_task_xml call exactly as it rendered before the two keywords existed.
# Raw string: the Windows paths carry literal backslashes.
EXPECTED_DEFAULT_XML = r"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>A fake task.</Description>
    <URI>\FakeFolder\FakeTask</URI>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <StartBoundary>2026-10-14T09:30:00</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT5M</Interval>
      </Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>C:\fake\Python314\pythonw.exe</Command>
      <Arguments>&quot;C:\fake\tool\tool.py&quot; --mode tick</Arguments>
      <WorkingDirectory>C:\fake\tool</WorkingDirectory>
    </Exec>
  </Actions>
</Task>"""


def _render(**settings: Any) -> str:
    """The golden call, with *settings* (the keywords under test) passed through."""
    return sa.render_task_xml(
        task_name=r"\FakeFolder\FakeTask",
        description="A fake task.",
        triggers=(sa.RepeatEvery(minutes=5, start=datetime(2026, 10, 14, 9, 30)),),
        logon_type="InteractiveToken",
        command=r"C:\fake\Python314\pythonw.exe",
        arguments=r'"C:\fake\tool\tool.py" --mode tick',
        working_directory=r"C:\fake\tool",
        execution_limit="PT10M",
        **settings,
    )


def _settings(xml: str) -> ET.Element:
    """The ``Settings`` element; encoded as UTF-16 because the declaration names it."""
    found = ET.fromstring(xml.encode("utf-16")).find(f"{_NS}Settings")
    assert found is not None
    return found


class DefaultOutputPinTests(unittest.TestCase):
    """Leaving both keywords out renders exactly what it did before they existed."""

    def test_default_call_is_byte_identical_to_the_golden_output(self) -> None:
        self.assertEqual(_render(), EXPECTED_DEFAULT_XML)

    def test_explicit_defaults_match_the_golden_output(self) -> None:
        self.assertEqual(
            _render(priority=7, restart_on_failure=None), EXPECTED_DEFAULT_XML
        )


class PriorityTests(unittest.TestCase):
    """``priority`` sets the task's process priority class, 0 (highest) to 10."""

    def test_priority_five_renders_in_settings(self) -> None:
        xml = _render(priority=5)
        self.assertIn("<Priority>5</Priority>", xml)
        self.assertEqual(_settings(xml).findtext(f"{_NS}Priority"), "5")

    def test_priority_bounds_are_accepted(self) -> None:
        for priority in (0, 10):
            with self.subTest(priority=priority):
                xml = _render(priority=priority)
                self.assertIn(f"<Priority>{priority}</Priority>", xml)

    def test_rejects_priority_outside_zero_to_ten_or_not_an_int(self) -> None:
        for bad in (-1, 11, True, 5.0, "5"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _render(priority=bad)


class RestartOnFailureTests(unittest.TestCase):
    """``restart_on_failure`` renders Task Scheduler's restart-after-failure policy."""

    def test_policy_renders_restart_element_inside_settings(self) -> None:
        xml = _render(restart_on_failure=sa.RestartPolicy(1, 3))
        restart = _settings(xml).find(f"{_NS}RestartOnFailure")
        assert restart is not None
        self.assertEqual(restart.findtext(f"{_NS}Interval"), "PT1M")
        self.assertEqual(restart.findtext(f"{_NS}Count"), "3")
        compact = "".join(line.strip() for line in xml.splitlines())
        self.assertIn(
            "<RestartOnFailure><Interval>PT1M</Interval><Count>3</Count>"
            "</RestartOnFailure>",
            compact,
        )

    def test_policy_fields_are_named(self) -> None:
        policy = sa.RestartPolicy(interval_minutes=2, count=4)
        self.assertEqual((policy.interval_minutes, policy.count), (2, 4))

    def test_schema_upper_bounds_are_accepted(self) -> None:
        # P31D (44640 minutes) and an unsignedByte count of 255 are the schema's maxima.
        xml = _render(restart_on_failure=sa.RestartPolicy(44640, 255))
        restart = _settings(xml).find(f"{_NS}RestartOnFailure")
        assert restart is not None
        self.assertEqual(restart.findtext(f"{_NS}Interval"), "PT44640M")
        self.assertEqual(restart.findtext(f"{_NS}Count"), "255")

    def test_rejects_interval_below_one_minute(self) -> None:
        for bad in (0, -1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _render(restart_on_failure=sa.RestartPolicy(bad, 3))

    def test_rejects_interval_past_the_schema_maximum_or_not_an_int(self) -> None:
        for bad in (44641, True, 1.5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _render(restart_on_failure=sa.RestartPolicy(bad, 3))  # type: ignore[arg-type] # non-int is the test

    def test_rejects_count_outside_one_to_255_or_not_an_int(self) -> None:
        for bad in (0, 256, True, 2.0):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _render(restart_on_failure=sa.RestartPolicy(1, bad))  # type: ignore[arg-type] # non-int is the test


if __name__ == "__main__":
    unittest.main()

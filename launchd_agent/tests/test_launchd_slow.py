"""A launchctl that answers late: the per-call bound, and how a caller tells slow from failed.

A timed-out call is known by the runner's own ``subprocess.TimeoutExpired``, never by message
text, so these tests check the flag and the exception type rather than the words alone.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path

import _launchd_fixtures as fx
import launchd_agent
from _launchd_fixtures import FakeLaunchctl
from launchd_agent import AgentState, LaunchdError, LaunchdTimeout


def _slow(argv: list[str], after: float = 60.0) -> subprocess.TimeoutExpired:
    """What the runner raises when *argv* ran past its bound of *after* seconds."""
    return subprocess.TimeoutExpired(argv, after)


class BoundsTest(unittest.TestCase):
    """The bounds, and that one wait outlasts the calls inside it."""

    def test_one_call_may_take_a_minute(self) -> None:
        self.assertEqual(60.0, launchd_agent.LAUNCHCTL_TIMEOUT_S)

    def test_a_wait_outlasts_one_whole_slow_call(self) -> None:
        # Else a first read that answers late spends the deadline, and an agent that has
        # settled by the next read is reported as stuck.
        self.assertGreater(
            launchd_agent.DEFAULT_DEADLINE_S, launchd_agent.LAUNCHCTL_TIMEOUT_S
        )

    def test_a_read_that_answers_just_in_time_leaves_room_for_another(self) -> None:
        fake = FakeLaunchctl(self).expect(fx.PRINT, fx.LOADED)
        fake.expect(fx.PRINT, fx.ABSENT)

        def answers_late() -> None:
            fake.now += launchd_agent.LAUNCHCTL_TIMEOUT_S - 1

        fake.before_each = answers_late
        launchd_agent.wait_for(fake.ctl(), fx.LABEL, AgentState.ABSENT)
        self.assertEqual([], fake.script)


class SlowPrintTest(unittest.TestCase):
    """``print_service`` marks an unknown answer that is only a late one."""

    def _print(self, answer: fx.Answer) -> launchd_agent.ServicePrint:
        fake = FakeLaunchctl(self).expect(fx.PRINT, answer)
        return launchd_agent.print_service(fake.ctl(), fx.LABEL)

    def test_a_timeout_is_unknown_and_marked(self) -> None:
        got = self._print(_slow(fx.PRINT))
        self.assertIs(AgentState.UNKNOWN, got.state)
        self.assertTrue(got.timed_out)

    def test_the_reason_names_the_bound_that_ran_out(self) -> None:
        # A caller may cap the call below the library's own bound (capped).
        self.assertEqual("timed out after 7 s", self._print(_slow(fx.PRINT, 7)).why)

    def test_no_other_answer_is_marked(self) -> None:
        answers: tuple[fx.Answer, ...] = (
            fx.LOADED,
            fx.ABSENT,
            (5, "", "timed out\n"),
            FileNotFoundError(2, "No such file"),
        )
        for answer in answers:
            with self.subTest(answer=answer):
                self.assertFalse(self._print(answer).timed_out)


class SlowErrorTest(unittest.TestCase):
    """Each verb raises LaunchdTimeout for a late answer and plain LaunchdError otherwise."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.plist = Path(folder.name) / f"{fx.LABEL}.plist"
        self.plist.write_bytes(b"<plist/>")

    def _raised(
        self, fake: FakeLaunchctl, act: Callable[[launchd_agent.Launchctl], object]
    ) -> LaunchdError:
        with self.assertRaises(LaunchdError) as caught:
            act(fake.ctl())
        self.assertEqual([], fake.script)
        self.assertTrue(str(caught.exception).startswith(f"{fx.LABEL}: "))
        return caught.exception

    def _wait(self, answer: fx.Answer) -> LaunchdError:
        fake = FakeLaunchctl(self).expect(fx.PRINT, answer)
        return self._raised(
            fake, lambda ctl: launchd_agent.wait_for(ctl, fx.LABEL, AgentState.LOADED)
        )

    def test_a_wait(self) -> None:
        self.assertIsInstance(self._wait(_slow(fx.PRINT)), LaunchdTimeout)
        self.assertNotIsInstance(self._wait((5, "", "boom")), LaunchdTimeout)

    def _switch_read(self, answer: fx.Answer) -> LaunchdError:
        fake = FakeLaunchctl(self).expect(fx.PRINT_DISABLED, answer)
        return self._raised(fake, lambda ctl: launchd_agent.is_disabled(ctl, fx.LABEL))

    def test_a_switch_read(self) -> None:
        late = self._switch_read(_slow(fx.PRINT_DISABLED))
        self.assertIsInstance(late, LaunchdTimeout)
        self.assertIn("print-disabled timed out", str(late))
        self.assertNotIsInstance(self._switch_read((1, "", "no")), LaunchdTimeout)

    def _disable(self, answer: fx.Answer) -> LaunchdError:
        fake = FakeLaunchctl(self).expect(fx.DISABLE, answer)
        return self._raised(
            fake, lambda ctl: launchd_agent.disable_agent(ctl, label=fx.LABEL)
        )

    def test_a_switch_write(self) -> None:
        late = self._disable(_slow(fx.DISABLE))
        self.assertIsInstance(late, LaunchdTimeout)
        self.assertIn("disable timed out", str(late))
        self.assertNotIsInstance(self._disable((1, "", "no")), LaunchdTimeout)

    def _enable(self, answer: fx.Answer) -> LaunchdError:
        fake = FakeLaunchctl(self).expect(fx.ENABLE, fx.OK).expect(fx.PRINT, answer)
        return self._raised(
            fake,
            lambda ctl: launchd_agent.enable_agent(
                ctl, label=fx.LABEL, plist_path=self.plist
            ),
        )

    def test_the_state_read_of_an_enable(self) -> None:
        self.assertIsInstance(self._enable(_slow(fx.PRINT)), LaunchdTimeout)
        self.assertNotIsInstance(self._enable((5, "", "boom")), LaunchdTimeout)


class ExitCodeTest(unittest.TestCase):
    """The one exit code for a status check that only ran out of time."""

    def test_it_is_the_conventional_try_again_code(self) -> None:
        self.assertEqual(75, launchd_agent.EXIT_TIMED_OUT)


class CappedTest(unittest.TestCase):
    """``capped`` keeps a caller with a short budget of its own on short calls."""

    def test_a_longer_bound_is_cut_to_the_limit(self) -> None:
        fake = FakeLaunchctl(self).expect(fx.PRINT, fx.LOADED)
        ctl = launchd_agent.capped(fake.ctl(), launchd_agent.SESSION_CALL_TIMEOUT_S)
        self.assertIs(AgentState.LOADED, launchd_agent.agent_state(ctl, fx.LABEL))
        self.assertEqual([10.0], fake.timeouts)

    def test_a_shorter_bound_is_kept(self) -> None:
        fake = FakeLaunchctl(self).expect(fx.PRINT, fx.OK)
        launchd_agent.capped(fake.ctl(), 10.0).run(fx.PRINT, 3.0)
        self.assertEqual([3.0], fake.timeouts)

    def test_everything_but_the_runner_is_kept(self) -> None:
        fake = FakeLaunchctl(self)
        ctl = launchd_agent.capped(fake.ctl(), 10.0)
        self.assertEqual(
            (fx.UID, fake.clock, fake.sleep), (ctl.uid, ctl.clock, ctl.sleep)
        )


if __name__ == "__main__":  # pragma: no cover - direct entry
    unittest.main()

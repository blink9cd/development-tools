#!/usr/bin/env python3
"""The directory-handle paths, on every platform: open a folder once, act through it.

On macOS and Linux the writer and the installer open the destination folder and name each
file relative to that handle, so a folder swapped for a link in between cannot redirect a
write. Windows has no such handles. These suites replace each module's own ``os`` name
with a stand-in that hands out handles and resolves names through them against a real
temporary folder, so the same assertions hold wherever they run. The stand-in refuses a
name that carries a path, and a handle that was never opened or is already closed.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union
from unittest import mock

import os_schedule_gen as sa
import sched_cli
import sched_install

_PROGRAM = "/opt/example/bin/report"
#: Far above any descriptor a test process holds, so a handle leaking into a real ``os``
#: call fails instead of touching some other open file.
_FIRST_HANDLE = 1_000_000
#: What a safe folder open must ask for, where the platform defines the flags.
_SAFE_DIR_FLAGS = getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


class _HandleOs:
    """An ``os`` with POSIX directory handles, backed by real files.

    Every call made through a handle is recorded as ``(function, name, handle)``. A
    function named in ``failures`` raises that error instead of acting.
    """

    name = "posix"

    def __init__(self) -> None:
        self.opened: List[Tuple[str, int]] = []
        self.live: Dict[int, str] = {}
        self.calls: List[Tuple[str, str, int]] = []
        self.failures: Dict[str, OSError] = {}

    def __getattr__(self, attribute: str) -> object:
        """Everything that takes no directory handle is the real ``os``."""
        return getattr(os, attribute)

    def _resolve(self, function: str, name: str, handle: Optional[int]) -> str:
        """The real path of *name* inside *handle*, after recording the call."""
        if handle is None or handle not in self.live:
            raise OSError(errno.EBADF, f"{function}: not an open folder: {handle}")
        if os.path.basename(name) != name:
            raise AssertionError(f"{function}: {name!r} is a path, not a bare name")
        self.calls.append((function, name, handle))
        if function in self.failures:
            raise self.failures[function]
        return os.path.join(self.live[handle], name)

    def open(
        self,
        path: Union[str, Path],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: Optional[int] = None,
    ) -> int:
        """Open a folder as a new handle, or a file inside *dir_fd* for real."""
        if dir_fd is not None:
            return os.open(self._resolve("open", str(path), dir_fd), flags, mode)
        os.listdir(path)  # raises just as opening a missing folder would
        handle = _FIRST_HANDLE + len(self.opened)
        self.opened.append((str(path), flags))
        self.live[handle] = str(path)
        return handle

    def close(self, handle: int) -> None:
        """Close *handle*; closing it twice is an error, as it is for a descriptor."""
        if self.live.pop(handle, None) is None:
            raise OSError(errno.EBADF, f"close: not an open folder: {handle}")

    def lstat(self, name: str, *, dir_fd: Optional[int] = None) -> os.stat_result:
        """Look at *name* itself, never at what it links to."""
        return os.lstat(self._resolve("lstat", name, dir_fd))

    def unlink(self, name: str, *, dir_fd: Optional[int] = None) -> None:
        """Remove *name* from the handle's folder."""
        os.unlink(self._resolve("unlink", name, dir_fd))

    def link(
        self, source: str, target: str, *, src_dir_fd: int, dst_dir_fd: int
    ) -> None:
        """Give *source* a second name; an existing *target* is an error."""
        old = self._resolve("link", source, src_dir_fd)
        os.link(old, self._resolve("link", target, dst_dir_fd))

    def replace(
        self, source: str, target: str, *, src_dir_fd: int, dst_dir_fd: int
    ) -> None:
        """Move *source* over *target*."""
        old = self._resolve("replace", source, src_dir_fd)
        os.replace(old, self._resolve("replace", target, dst_dir_fd))


class HandleTestCase(unittest.TestCase):
    """A temporary folder, and both modules running on the stand-in ``os``."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.fake = _HandleOs()
        for module in (sched_cli, sched_install):
            patcher = mock.patch.object(module, "os", self.fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        #: Each scheduler command, with how many handles were open when it ran.
        self.commands: List[Tuple[str, int]] = []

    def run_command(self, argv: List[str]) -> sched_install.CommandResult:
        """Record *argv* instead of running it."""
        self.commands.append((" ".join(argv), len(self.fake.live)))
        return sched_install.CommandResult(0)

    def run_cli(self, *extra: str) -> Tuple[int, str, str]:
        """Run the command line on a systemd host whose home is the temporary folder."""
        host = sched_install.InstallHost(
            platform="linux",
            home=self.root,
            uid=501,
            environ={},
            has_systemd=True,
            run_cmd=self.run_command,
            is_file=lambda p: p == "/usr/bin/systemctl",
        )
        args = sa.build_parser().parse_args(["--name", "job", *extra])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sched_cli.run(args, today=lambda: date(2026, 1, 5), host=host)
        return code, out.getvalue(), err.getvalue()

    def assert_one_handle_used_and_closed(self, folder: Path) -> None:
        """*folder* was opened once and safely, carried every call, and was closed."""
        self.assertEqual([path for path, _flags in self.fake.opened], [str(folder)])
        self.assertEqual(self.fake.opened[0][1] & _SAFE_DIR_FLAGS, _SAFE_DIR_FLAGS)
        self.assertEqual({call[2] for call in self.fake.calls}, {_FIRST_HANDLE})
        self.assertEqual(self.fake.live, {})

    def looked_up(self) -> List[str]:
        """The names checked for existence, in order."""
        return [name for function, name, _fd in self.fake.calls if function == "lstat"]


class WriteThroughHandleTests(HandleTestCase):
    """Plain file output: ``--output-dir`` is opened once and closed however it ends."""

    def write(self, *extra: str) -> Tuple[int, str, str]:
        """Write the cron line into the temporary folder."""
        return self.run_cli(
            *("--time", "06:30", "--program", _PROGRAM, "--target", "cron"),
            *("--output-dir", str(self.root), *extra),
        )

    def test_a_missing_name_reads_as_absent_and_is_written(self) -> None:
        code, out, err = self.write()
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), [str(self.root / "job.crontab")])
        self.assertEqual(self.looked_up(), ["job.crontab"])
        self.assertEqual(
            [path.name for path in self.root.iterdir()],
            ["job.crontab"],
            "the temporary file must not outlive the write",
        )
        self.assert_one_handle_used_and_closed(self.root)

    def test_an_existing_name_is_refused_then_replaced_with_force(self) -> None:
        target = self.root / "job.crontab"
        target.write_bytes(b"keep\n")
        code, out, err = self.write()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("already exists", err)
        self.assertEqual(target.read_bytes(), b"keep\n")
        self.assert_one_handle_used_and_closed(self.root)
        code, _out, err = self.write("--force")
        self.assertEqual(code, 0, err)
        self.assertIn(_PROGRAM.encode(), target.read_bytes())
        self.assertEqual(self.fake.live, {})

    def test_a_dangling_link_counts_as_existing(self) -> None:
        link = self.root / "job.crontab"
        os.symlink(self.root / "absent", link)
        code, _out, err = self.write()
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        self.assertEqual(self.looked_up(), ["job.crontab"])
        self.assertTrue(link.is_symlink())
        self.assert_one_handle_used_and_closed(self.root)

    def test_a_failed_write_cleans_up_and_closes_the_handle(self) -> None:
        self.fake.failures["link"] = OSError("disk full")
        code, out, err = self.write()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("disk full", err)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assert_one_handle_used_and_closed(self.root)


class InstallThroughHandleTests(HandleTestCase):
    """``--install``: both units go through one handle, closed before any command runs."""

    def setUp(self) -> None:
        super().setUp()
        self.units = self.root / ".config" / "systemd" / "user"

    def install(self) -> Tuple[int, str, str]:
        """Install the job's two systemd units."""
        return self.run_cli(
            "--time", "06:30", "--program", _PROGRAM, "--install", "--apply"
        )

    def test_missing_names_are_written_and_the_handle_closed_first(self) -> None:
        code, _out, err = self.install()
        self.assertEqual(code, 0, err)
        self.assertEqual(
            sorted(path.name for path in self.units.iterdir()),
            ["job.service", "job.timer"],
        )
        self.assertEqual(self.looked_up(), ["job.service", "job.timer"])
        self.assert_one_handle_used_and_closed(self.units)
        self.assertEqual(
            self.commands,
            [
                ("/usr/bin/systemctl --user daemon-reload", 0),
                ("/usr/bin/systemctl --user enable --now job.timer", 0),
            ],
        )

    def test_an_existing_file_or_dangling_link_stops_the_install(self) -> None:
        self.units.mkdir(parents=True)
        (self.units / "job.service").write_bytes(b"keep\n")
        os.symlink(self.root / "absent", self.units / "job.timer")
        code, out, err = self.install()
        self.assertEqual((code, out), (1, ""))
        self.assertIn("job.service already exists", err)
        self.assertIn("job.timer already exists", err)
        self.assertEqual((self.units / "job.service").read_bytes(), b"keep\n")
        self.assertTrue((self.units / "job.timer").is_symlink())
        self.assertEqual(self.commands, [])
        self.assert_one_handle_used_and_closed(self.units)

    def test_a_failed_write_closes_the_handle_and_runs_no_command(self) -> None:
        self.fake.failures["link"] = OSError("disk full")
        code, _out, err = self.install()
        self.assertEqual(code, 2)
        self.assertIn("disk full", err)
        self.assertEqual(list(self.units.iterdir()), [])
        self.assertEqual(self.commands, [])
        self.assert_one_handle_used_and_closed(self.units)


class UninstallThroughHandleTests(HandleTestCase):
    """``--uninstall``: each unit is removed through a handle that is always closed."""

    def setUp(self) -> None:
        super().setUp()
        self.units = self.root / ".config" / "systemd" / "user"
        self.service, self.timer = (
            self.units / "job.service",
            self.units / "job.timer",
        )

    def uninstall(self) -> Tuple[int, List[str], str]:
        """Uninstall the job; stdout comes back as lines."""
        code, out, err = self.run_cli("--uninstall", "--apply")
        return code, out.splitlines(), err

    def assert_reloaded(self) -> None:
        """The closing command ran, with no handle still open."""
        self.assertEqual(
            self.commands[-1], ("/usr/bin/systemctl --user daemon-reload", 0)
        )

    def test_each_file_is_removed_through_its_own_handle(self) -> None:
        self.units.mkdir(parents=True)
        self.service.write_bytes(b"s")
        self.timer.write_bytes(b"t")
        code, out, err = self.uninstall()
        self.assertEqual(code, 0, err)
        self.assertEqual(list(self.units.iterdir()), [])
        self.assertIn(str(self.service), out)
        self.assertIn(str(self.timer), out)
        self.assertEqual(
            self.fake.calls,
            [
                ("unlink", "job.service", _FIRST_HANDLE),
                ("unlink", "job.timer", _FIRST_HANDLE + 1),
            ],
        )
        for path, flags in self.fake.opened:
            self.assertEqual(path, str(self.units))
            self.assertEqual(flags & _SAFE_DIR_FLAGS, _SAFE_DIR_FLAGS)
        self.assertEqual(self.fake.live, {})
        self.assert_reloaded()

    def test_a_file_already_gone_is_skipped_and_its_handle_closed(self) -> None:
        self.units.mkdir(parents=True)
        self.timer.write_bytes(b"t")
        code, out, err = self.uninstall()
        self.assertEqual(code, 0, err)
        self.assertNotIn(str(self.service), out)
        self.assertIn(str(self.timer), out)
        self.assertFalse(self.timer.exists())
        self.assertEqual(len(self.fake.opened), 2)
        self.assertEqual(self.fake.live, {})
        self.assert_reloaded()

    def test_a_missing_folder_removes_nothing_and_still_reloads(self) -> None:
        code, out, err = self.uninstall()
        self.assertEqual(code, 0, err)
        self.assertNotIn(str(self.service), out)
        self.assertNotIn(str(self.timer), out)
        self.assertEqual((self.fake.opened, self.fake.calls), ([], []))
        self.assert_reloaded()

    def test_a_failed_removal_stops_and_closes_the_handle(self) -> None:
        self.units.mkdir(parents=True)
        self.service.write_bytes(b"s")
        self.fake.failures["unlink"] = OSError("busy")
        code, _out, err = self.uninstall()
        self.assertEqual(code, 2)
        self.assertIn(f"could not remove {self.service}: busy", err)
        self.assertTrue(self.service.exists())
        self.assert_one_handle_used_and_closed(self.units)
        self.assertNotIn(("/usr/bin/systemctl --user daemon-reload", 0), self.commands)


if __name__ == "__main__":
    unittest.main()

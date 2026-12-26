"""Grouped suite: what ``private=True`` refuses on Windows, by real links and another account.

A junction stands in for the symlink wherever either would do, because any account may make
one. The file another account owns is one Windows ships; it is only ever probed, and the
refusal comes before the probe would lock it.

Entry point assumptions: loaded by the folder's aggregator, or run alone. The insert below
reaches the subject one folder up, never the working directory.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import run_lock  # noqa: E402 - import follows the sys.path bootstrap above
from _run_lock_cases import TempDirCase  # noqa: E402 - beside this module

# An ``if``, so the type check's other passes read the Windows-only names as unreachable.
if sys.platform == "win32":  # pragma: only-on win32
    import _winapi

    #: The right to read a file's attributes and nothing else, its account SID included.
    _FILE_READ_ATTRIBUTES = 0x80

    class LinkTests(TempDirCase):
        """A junction where the lock file, or a folder on the way to it, belongs."""

        def setUp(self) -> None:
            super().setUp()
            self.elsewhere = self.root / "elsewhere"
            self.elsewhere.mkdir()

        def test_a_junction_at_the_lock_path_is_refused_by_both_calls(self) -> None:
            self.lock_path.parent.mkdir()
            _winapi.CreateJunction(str(self.elsewhere), str(self.lock_path))
            calls: list[Callable[[], object]] = [
                lambda: run_lock.acquire(self.lock_path, private=True),
                lambda: run_lock.is_held(self.lock_path, private=True),
            ]
            for call in calls:
                with self.assertRaises(OSError) as caught:
                    call()
                self.assertEqual(caught.exception.errno, errno.ELOOP)

        def test_a_junction_planted_as_the_parent_is_refused(self) -> None:
            """``lstat`` calls a junction a directory, so the mode alone would pass it."""
            target = str(self.lock_path.parent)

            def plant(path: "str | os.PathLike[str]", _mode: int = 0o777) -> None:
                _winapi.CreateJunction(str(self.elsewhere), target)
                raise FileExistsError(errno.EEXIST, "planted", os.fspath(path))

            with (
                mock.patch.object(run_lock.os, "mkdir", side_effect=plant),
                self.assertRaises(OSError) as caught,
            ):
                run_lock.acquire(self.lock_path, private=True)
            self.assertIn("not a real directory", str(caught.exception))
            self.assertEqual(list(self.elsewhere.iterdir()), [])

    class OwnerTests(TempDirCase):
        """Whose file it is, read from the open file itself."""

        def test_a_file_the_system_owns_is_refused(self) -> None:
            system_file = Path(os.environ["SystemRoot"]) / "win.ini"
            with self.assertRaises(OSError) as caught:
                run_lock.is_held(system_file, private=True)
            self.assertIn("owned by another user", str(caught.exception))

        def test_a_file_the_administrators_group_owns_is_accepted(self) -> None:
            """What this user's own elevated run leaves behind."""
            administrators = run_lock._ADMINISTRATORS_SID
            with mock.patch.object(run_lock, "_owner_sid", return_value=administrators):
                lock = run_lock.acquire(self.lock_path, private=True)
                assert lock is not None
                lock.release()

        def test_an_owner_windows_will_not_tell_is_an_error(self) -> None:
            path = self.root / "file"
            path.write_bytes(b"")
            fd = run_lock._open_itself(
                path, _FILE_READ_ATTRIBUTES, run_lock._OPEN_EXISTING
            )
            self.addCleanup(os.close, fd)
            with self.assertRaises(PermissionError):
                run_lock._owner_sid(fd)

    class ParentTests(TempDirCase):
        """The folder a private lock makes for itself."""

        def test_it_takes_its_permissions_from_the_folder_above(self) -> None:
            """A closed one made by an elevated run would shut out the user's other runs."""
            lock = run_lock.acquire(self.lock_path, private=True)
            assert lock is not None
            lock.release()
            # reliability: ignore[RL005] icacls starts no child to hold the pipes open
            shown = subprocess.run(
                ["icacls", str(self.lock_path.parent)],
                capture_output=True,
                check=True,
                timeout=30,
            )
            # icacls marks each entry a folder inherited with (I).
            self.assertIn(b"(I)", shown.stdout)

    class DescriptorTests(TempDirCase):
        """What becomes of the handle Windows gives."""

        def test_a_child_process_does_not_inherit_the_lock(self) -> None:
            """An inherited handle would keep the lock held after its holder died."""
            lock = run_lock.acquire(self.lock_path, private=True)
            assert lock is not None and lock._fd is not None
            self.addCleanup(lock.release)
            self.assertFalse(os.get_inheritable(lock._fd))

        def test_a_handle_that_gets_no_descriptor_is_closed(self) -> None:
            failure = OSError(errno.EMFILE, "too many open files")
            with (
                mock.patch.object(
                    run_lock.msvcrt, "open_osfhandle", side_effect=failure
                ),
                self.assertRaises(OSError) as caught,
            ):
                run_lock.acquire(self.lock_path, private=True)
            self.assertEqual(caught.exception.errno, errno.EMFILE)
            # Windows refuses to delete a file while a handle that forbids it is open.
            self.lock_path.unlink()

        def test_a_file_windows_cannot_describe_is_closed(self) -> None:
            failure = OSError(errno.EIO, "cannot say")
            with (
                mock.patch.object(run_lock.os, "fstat", side_effect=failure),
                self.assertRaises(OSError) as caught,
            ):
                run_lock.acquire(self.lock_path, private=True)
            self.assertEqual(caught.exception.errno, errno.EIO)
            self.lock_path.unlink()

        def test_a_failed_windows_call_raises_what_windows_says(self) -> None:
            with (
                mock.patch.object(run_lock.ctypes, "get_last_error", return_value=5),
                self.assertRaises(PermissionError),
            ):
                run_lock._check(0)


class GroupTests(unittest.TestCase):
    """Off Windows this file would otherwise yield nothing, which reads as a lost suite."""

    def test_the_windows_names_exist_only_on_windows(self) -> None:
        self.assertEqual(hasattr(run_lock, "_owner_sid"), sys.platform == "win32")


if __name__ == "__main__":  # pragma: no cover - direct execution entry point
    unittest.main()

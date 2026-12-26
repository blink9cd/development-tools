"""Grouped suite: the mode a staging file is created with, and the mode it ends at.

Every failure here has one symptom: for a moment a file being written sat on disk under
a wider mode than the one it was to be published with, so another account could open
it then and keep reading after the mode was narrowed; or closing that window moved the
mode a finished file lands at. The creation mode is read at the `os.open` seam and,
on a host with mode bits, from the file itself at the moment its mode is set.

Entry point assumptions: loaded by the folder's aggregator, or run alone. The insert
below reaches the subject one folder up, never the working directory.
"""

from __future__ import annotations

import os
import stat
import sys
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import atomic_write  # noqa: E402 - import follows the sys.path bootstrap above
from _scratch import Scratch  # noqa: E402 - beside this module

#: Readable and writable by the account that made the file, and by no other.
PRIVATE = 0o600
#: What a plain `open(path, "wb")` asks for on a new file, before the umask.
PLAIN = 0o666


class CreationModeTest(Scratch):
    """What the staging file's `os.open` asks the host for."""

    def creation_modes(self, write: Callable[[], object]) -> list[int]:
        """The mode each creating `os.open` was handed while *write* ran."""
        seen: list[int] = []
        real_open = os.open

        def recording_open(path: Path, flags: int, mode: int = 0o777) -> int:
            if flags & os.O_CREAT:
                seen.append(mode)
            return real_open(path, flags, mode)

        with mock.patch.object(atomic_write.os, "open", recording_open):
            write()
        return seen

    def test_a_file_with_a_mode_to_carry_is_staged_private(self) -> None:
        kept = self.folder / "kept.txt"
        kept.write_bytes(b"old\n")
        writes: dict[str, Callable[[], object]] = {
            "the served default": lambda: atomic_write.replace_bytes(
                self.folder / "served.txt", b"new\n"
            ),
            "a mode given": lambda: atomic_write.replace_text(
                self.folder / "wide.txt", "new\n", mode=0o664
            ),
            "a mode kept": lambda: atomic_write.replace_bytes(
                kept, b"new\n", mode=atomic_write.PRESERVE
            ),
            "a file created once": lambda: atomic_write.create_bytes(
                self.folder / "once.txt", b"new\n"
            ),
        }
        for case, write in writes.items():
            with self.subTest(case=case):
                self.assertEqual(self.creation_modes(write), [PRIVATE])

    def test_a_new_file_with_no_mode_to_keep_is_staged_as_a_plain_write(self) -> None:
        # Nothing is set on it afterward, so the mode it is created with is the mode
        # it is published with: no moment exists in which it is wider than that, and
        # asking for anything narrower would ignore the caller's umask.
        fresh = self.folder / "fresh.txt"
        modes = self.creation_modes(
            lambda: atomic_write.replace_bytes(
                fresh, b"new\n", mode=atomic_write.PRESERVE
            )
        )
        self.assertEqual(modes, [PLAIN])

    @unittest.skipIf(os.name == "nt", "symlinks need a privilege on Windows")
    def test_preserve_does_not_copy_mode_from_a_symlink_target(self) -> None:
        # H23: _existing_mode must use lstat and return None for symlinks/non-regular
        # files rather than copying the symlink target's permission bits.
        real = self.folder / "secret.sh"
        real.write_bytes(b"secret\n")
        real.chmod(0o777)
        link = self.folder / "link.txt"
        link.symlink_to(real)
        self.assertIsNone(atomic_write._existing_mode(link))

    def test_existing_mode_masks_special_bits_and_ignores_directories(self) -> None:
        folder = self.folder / "subdir"
        folder.mkdir()
        self.assertIsNone(atomic_write._existing_mode(folder))
        fake_stat = mock.MagicMock(st_mode=stat.S_IFREG | 0o4755, st_file_attributes=0)
        with mock.patch.object(Path, "lstat", return_value=fake_stat):
            self.assertEqual(atomic_write._existing_mode(self.folder / "suid"), 0o755)

    def test_replace_bytes_closes_descriptor_when_fdopen_fails(self) -> None:
        # If os.fdopen fails before returning a handle, descriptor must still be
        # closed before the staging file is unlinked.
        closed: list[int] = []
        opened: list[int] = []
        real_open = os.open
        real_close = os.close

        def tracking_open(path: Path, flags: int, mode: int = 0o777) -> int:
            fd = real_open(path, flags, mode)
            opened.append(fd)
            return fd

        def tracking_close(fd: int) -> None:
            closed.append(fd)
            real_close(fd)

        target = self.folder / "fdopen-fail.txt"
        for exc in (OSError("fdopen failed"), KeyboardInterrupt()):
            opened.clear()
            closed.clear()
            with (
                self.subTest(exc=type(exc).__name__),
                mock.patch.object(atomic_write.os, "open", tracking_open),
                mock.patch.object(atomic_write.os, "close", tracking_close),
                mock.patch.object(atomic_write.os, "fdopen", side_effect=exc),
                self.assertRaises(type(exc)),
            ):
                atomic_write.replace_bytes(target, b"data\n")
            self.assertEqual(closed, opened)
            self.assertEqual(self.leftovers(), [])

    def test_staging_name_caps_long_ascii_and_utf8_target_names(self) -> None:
        # L22: long target names must be bounded so affixes never exceed 255 bytes.
        long_ascii = "a" * 250
        long_utf8 = "\u00e9" * 150
        for target_name in (long_ascii, long_utf8):
            with self.subTest(length=len(target_name)):
                staged = atomic_write.staging_name(target_name, "0123456789abcdef")
                self.assertLessEqual(len(staged.encode("utf-8")), 255)
                self.assertTrue(staged.endswith(atomic_write.STAGING_SUFFIX))


@unittest.skipIf(os.name == "nt", "POSIX mode bits are not meaningful on NTFS")
class ModeOnDiskTest(Scratch):
    """The staging file's real mode before it is set, and the finished file's after."""

    def with_umask(self, mask: int) -> None:
        """Run the rest of this test under *mask*."""
        self.addCleanup(os.umask, os.umask(mask))

    def test_no_umask_can_leave_the_staging_file_open_to_others(self) -> None:
        # A umask of zero is the widest a caller can run under: the staging file
        # would be created 0666 if the creation mode were the plain one.
        self.with_umask(0)
        found: list[int] = []
        # Looked up by name: the checker also runs for Windows, whose os has none
        # below Python 3.13, and this class is skipped there.
        real_fchmod: Callable[[int, int], None] = getattr(os, "fchmod")

        def recording_fchmod(descriptor: int, mode: int) -> None:
            found.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
            real_fchmod(descriptor, mode)

        with mock.patch.object(atomic_write.os, "fchmod", recording_fchmod):
            atomic_write.replace_bytes(self.folder / "served.txt", b"new\n")
            atomic_write.create_bytes(self.folder / "once.txt", b"new\n")
        self.assertEqual(found, [PRIVATE, PRIVATE])

    def test_each_finished_file_lands_at_the_mode_it_always_did(self) -> None:
        for mask in (0, 0o027, 0o077):
            with self.subTest(umask=oct(mask)):
                self.with_umask(mask)
                folder = self.folder / f"under-{mask:03o}"
                folder.mkdir(mode=0o700)
                kept = folder / "kept.sh"
                kept.write_bytes(b"old\n")
                kept.chmod(0o750)
                atomic_write.replace_bytes(folder / "served.txt", b"new\n")
                atomic_write.replace_bytes(folder / "wide.txt", b"new\n", mode=0o664)
                atomic_write.replace_bytes(folder / "narrow.txt", b"new\n", mode=0o400)
                atomic_write.replace_bytes(kept, b"new\n", mode=atomic_write.PRESERVE)
                atomic_write.replace_bytes(
                    folder / "fresh.txt", b"new\n", mode=atomic_write.PRESERVE
                )
                atomic_write.create_bytes(folder / "once.txt", b"new\n")
                atomic_write.create_bytes(folder / "secret.txt", b"new\n", mode=0o600)
                landed = {
                    entry.name: stat.S_IMODE(entry.stat().st_mode)
                    for entry in folder.iterdir()
                }
                self.assertEqual(
                    landed,
                    {
                        "served.txt": 0o644,
                        "wide.txt": 0o664,
                        "narrow.txt": 0o400,
                        "kept.sh": 0o750,
                        "fresh.txt": PLAIN & ~mask,
                        "once.txt": 0o644,
                        "secret.txt": 0o600,
                    },
                )


if __name__ == "__main__":  # pragma: no cover - direct execution entry point
    unittest.main()

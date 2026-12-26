#!/usr/bin/env python3
"""The regular-file reader under a root: it leaks no descriptor and never leaves the root.

A member and a promoted manifest are both read relative to a descriptor on their root. That
descriptor is closed on every read, however many there are, and a name is refused unless it
is a safe relative name: ``dir_fd`` is ignored for an absolute path, and ``O_NOFOLLOW_ANY``
does not refuse a ``..`` component, so either would otherwise read a file outside the root.

Every file is in the case's own resolved temp dir, so no symlink above the root takes part.
"""

from __future__ import annotations

import errno
import os
import stat
import tempfile
import threading
import unittest
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar
from unittest import mock

import _fixtures as fx  # noqa: F401 - installs the src/ bootstrap

import atomic_write
import backup_fs as bfs
import backup_zip as bz

_T = TypeVar("_T")

#: Reads in one batch: a leaked descriptor per read shows as this many more open.
_READS = 20
_BOUND_S = 5.0


def _open_descriptors() -> int:
    """How many descriptors this process holds open, as its /dev/fd lists them."""
    return len(os.listdir("/dev/fd"))


class RegularReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.tmp / "root"
        self.root.mkdir()
        (self.root / "inside.txt").write_bytes(b"inside")
        self.outside = self.tmp / "outside.txt"
        self.outside.write_bytes(b"outside")

    def test_a_batch_of_reads_leaves_no_descriptor_open(self) -> None:
        bz.read_regular_file(self.root, "inside.txt")
        before = _open_descriptors()
        for _ in range(_READS):
            self.assertEqual(
                bz.read_regular_file(self.root, "inside.txt")[0], b"inside"
            )
        self.assertEqual(_open_descriptors(), before)

    def test_a_name_that_could_leave_the_root_is_refused_before_it_is_opened(
        self,
    ) -> None:
        # The first two, opened as given, read the regular file outside the root; the third
        # passes through a file, and is refused by its name before any open is tried.
        for rel in (
            "../outside.txt",
            str(self.outside),
            "inside.txt/../../outside.txt",
        ):
            with self.subTest(rel=rel):
                with self.assertRaises(OSError):
                    bz.read_regular_file(self.root, rel)
                self.assertIsNone(bz.read_member(self.root, rel, _BOUND_S))

    def test_win32_open_regular_rejects_reparse_point_and_fstat_mismatch(self) -> None:
        sub = self.root / "sub"
        sub.mkdir()
        target = sub / "data.txt"
        target.write_bytes(b"payload")

        # Valid regular file succeeds and returns a readable descriptor.
        fd, status = bfs._open_regular_win32(self.root, "sub/data.txt")
        with os.fdopen(fd, "rb") as handle:
            self.assertEqual(handle.read(), b"payload")
        self.assertTrue(stat.S_ISREG(status.st_mode))

        # Unsafe names (backslash, colon, parent traversal) are refused before lstat.
        for bad in ("sub\\data.txt", "C:data.txt", "../outside.txt"):
            with self.subTest(bad=bad), self.assertRaises(OSError) as caught:
                bfs._open_regular_win32(self.root, bad)
            self.assertEqual(caught.exception.errno, errno.EINVAL)

        # Directory component carrying FILE_ATTRIBUTE_REPARSE_POINT (NTFS junction) is refused.
        real_lstat = Path.lstat

        def junction_lstat(path: Path) -> object:
            info = real_lstat(path)
            if path == sub:
                return mock.Mock(
                    st_mode=info.st_mode,
                    st_dev=info.st_dev,
                    st_ino=info.st_ino,
                    st_file_attributes=atomic_write.REPARSE_POINT,
                )
            return info

        with (
            mock.patch.object(Path, "lstat", autospec=True, side_effect=junction_lstat),
            self.assertRaises(OSError) as caught,
        ):
            bfs._open_regular_win32(self.root, "sub/data.txt")
        self.assertEqual(caught.exception.errno, errno.ELOOP)

        # Non-regular final target (a directory) is refused before open.
        with self.assertRaises(OSError) as caught:
            bfs._open_regular_win32(self.root, "sub")
        self.assertEqual(caught.exception.errno, errno.EINVAL)

        # Swapped file, zero st_ino, and non-regular fstat all fail closed and close fd.
        real_fstat = os.fstat
        real_close = os.close
        other_stat = (self.root / "inside.txt").lstat()
        dir_stat = real_lstat(sub)
        zero_ino_stat = mock.Mock(
            st_mode=other_stat.st_mode, st_dev=other_stat.st_dev, st_ino=0
        )
        for label, fake_stat, expected_errno in (
            ("inode-mismatch", other_stat, errno.ELOOP),
            ("zero-inode", zero_ino_stat, errno.ELOOP),
            ("non-regular-fstat", dir_stat, errno.EINVAL),
        ):
            closed_fds: list[int] = []

            def spy_close(fd: int, bucket: list[int] = closed_fds) -> None:
                bucket.append(fd)
                real_close(fd)

            with (
                self.subTest(case=label),
                mock.patch.object(os, "fstat", return_value=fake_stat),
                mock.patch.object(os, "close", side_effect=spy_close),
                self.assertRaises(OSError) as caught,
            ):
                bfs._open_regular_win32(self.root, "sub/data.txt")
            self.assertEqual(caught.exception.errno, expected_errno)
            self.assertEqual(len(closed_fds), 1)
        self.assertIs(os.fstat, real_fstat)


class SpoolAndZip64Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.tmp / "root"
        self.root.mkdir()
        (self.root / "inside.txt").write_bytes(b"inside")
        self.out = self.tmp / "staging" / "extras.zip"

    def test_write_zip_spools_rolled_over_members_in_output_parent(self) -> None:
        seen_dirs: "list[object]" = []
        real_spool = tempfile.SpooledTemporaryFile

        def spy_spool(
            max_size: int = 0,
            dir: "str | None" = None,
        ) -> "tempfile.SpooledTemporaryFile[bytes]":
            seen_dirs.append(dir)
            return real_spool(max_size=max_size, dir=dir)

        with mock.patch.object(tempfile, "SpooledTemporaryFile", side_effect=spy_spool):
            result = bz.write_zip(
                self.out, (bz.ZipSource("root", self.root, ("inside.txt",)),)
            )
        self.assertEqual(result.failed, ())
        self.assertEqual(seen_dirs, [str(self.out.parent)])
        self.assertEqual([p.name for p in self.out.parent.iterdir()], ["extras.zip"])

    def test_read_member_timeout_cancels_stream_and_closes_spool(self) -> None:
        created: "list[tempfile.SpooledTemporaryFile[bytes]]" = []
        cancel_seen = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        real_spool = tempfile.SpooledTemporaryFile

        def spy_spool(
            max_size: int = 0,
            dir: "str | None" = None,
        ) -> "tempfile.SpooledTemporaryFile[bytes]":
            spool = real_spool(max_size=max_size, dir=dir)
            created.append(spool)
            return spool

        def slow_stream(
            root: Path,
            rel: str,
            sink: object,
            *,
            chunk_bytes: int = bfs.STREAM_CHUNK_BYTES,
            cancel: "threading.Event | None" = None,
        ) -> "tuple[os.stat_result, str, int]":
            try:
                release.wait(5.0)
                if cancel is not None and cancel.is_set():
                    cancel_seen.set()
                    raise OSError(errno.ECANCELED, "canceled")
                return os.stat(root / rel), "0" * 64, 6
            finally:
                finished.set()

        with (
            mock.patch.object(tempfile, "SpooledTemporaryFile", side_effect=spy_spool),
            mock.patch.object(bz, "stream_regular_file", side_effect=slow_stream),
        ):
            try:
                self.assertIsNone(bz.read_member(self.root, "inside.txt", 0.05))
            finally:
                release.set()
                finished.wait(5.0)
        self.assertTrue(cancel_seen.is_set())
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

    def test_read_member_closes_spool_when_stream_finishes_after_timeout(self) -> None:
        created: "list[tempfile.SpooledTemporaryFile[bytes]]" = []
        release = threading.Event()
        finished = threading.Event()
        real_spool = tempfile.SpooledTemporaryFile

        def spy_spool(
            max_size: int = 0,
            dir: "str | None" = None,
        ) -> "tempfile.SpooledTemporaryFile[bytes]":
            spool = real_spool(max_size=max_size, dir=dir)
            created.append(spool)
            return spool

        def ignoring_cancel_stream(
            root: Path,
            rel: str,
            sink: object,
            *,
            chunk_bytes: int = bfs.STREAM_CHUNK_BYTES,
            cancel: "threading.Event | None" = None,
        ) -> "tuple[os.stat_result, str, int]":
            try:
                release.wait(5.0)
                return os.stat(root / rel), "0" * 64, 6
            finally:
                finished.set()

        with (
            mock.patch.object(tempfile, "SpooledTemporaryFile", side_effect=spy_spool),
            mock.patch.object(
                bz, "stream_regular_file", side_effect=ignoring_cancel_stream
            ),
        ):
            try:
                self.assertIsNone(bz.read_member(self.root, "inside.txt", 0.05))
            finally:
                release.set()
                finished.wait(5.0)
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

    def test_read_member_closes_handed_off_spool_on_late_timeout_race(self) -> None:
        created: "list[tempfile.SpooledTemporaryFile[bytes]]" = []
        real_spool = tempfile.SpooledTemporaryFile

        def spy_spool(
            max_size: int = 0,
            dir: "str | None" = None,
        ) -> "tempfile.SpooledTemporaryFile[bytes]":
            spool = real_spool(max_size=max_size, dir=dir)
            created.append(spool)
            return spool

        def stream_then_timeout(call: Callable[[], _T], _timeout: float) -> "_T | None":
            call()
            raise bfs.ReadTimedOut

        with (
            mock.patch.object(tempfile, "SpooledTemporaryFile", side_effect=spy_spool),
            mock.patch.object(
                bz,
                "stream_regular_file",
                return_value=(os.stat(self.root / "inside.txt"), "0" * 64, 6),
            ),
            mock.patch.object(bz, "call_or_late", side_effect=stream_then_timeout),
        ):
            self.assertIsNone(bz.read_member(self.root, "inside.txt", 0.05))
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)

    def test_stream_regular_file_stops_between_chunks_when_canceled(self) -> None:
        (self.root / "multi.bin").write_bytes(b"abcdefghijkl")
        cancel = threading.Event()
        chunks: list[bytes] = []

        class _CancelingSink:
            def write(self, data: bytes, /) -> int:
                chunks.append(data)
                cancel.set()
                return len(data)

        with self.assertRaises(OSError) as caught:
            bfs.stream_regular_file(
                self.root,
                "multi.bin",
                _CancelingSink(),
                chunk_bytes=4,
                cancel=cancel,
            )
        self.assertEqual(caught.exception.errno, errno.ECANCELED)
        self.assertEqual(chunks, [b"abcd"])

    def test_zip64_margin_covers_incompressible_deflate_overhead(self) -> None:
        # Just below ZIP64_LIMIT, incompressible stored blocks add ~5 bytes per 65,535 bytes.
        near_limit = zipfile.ZIP64_LIMIT - 1024
        self.assertTrue(bz._needs_zip64(near_limit))
        self.assertFalse(bz._needs_zip64(1024))

    def test_excluded_matches_nfc_and_nfd_equivalently(self) -> None:
        (self.root / "caf\u00e9.txt").write_bytes(b"secret")
        result = bz.write_zip(
            self.out,
            (
                bz.ZipSource(
                    "root",
                    self.root,
                    ("*.txt",),
                    excluded=frozenset({"cafe\u0301.txt"}),
                ),
            ),
        )
        self.assertEqual([m.name for m in result.members], ["root/inside.txt"])


if __name__ == "__main__":
    unittest.main()

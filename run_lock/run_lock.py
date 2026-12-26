"""Hold an exclusive OS lock on a file for a process's lifetime, and probe whether one is held.

Why this exists
---------------
A scheduled job that must never run twice, and a status reader that must tell a RUNNING job
from a DEAD one, need the same primitive: a lock the kernel releases when its holder dies,
SIGKILL included. With it, "the record says in progress and the lock is free" means the holder
died, with no process-ID guesswork. Process IDs recycle fast enough on a busy machine that a
recorded one proves nothing an hour later.

``flock(2)`` on POSIX and ``msvcrt.locking`` on Windows both have that property. Each lock
belongs to the OPEN FILE rather than the process, so a second :func:`acquire` of the same path
is refused even inside the process that holds the first.

Windows frees a dead holder's lock after the process exits rather than as it exits, so there a
probe made just after a kill can still read held for a moment. A free lock still proves its
holder is gone; only a held one can briefly outlive it.

The lock file is never deleted. Unlinking it races a concurrent opener: the second process can
lock a file the first has just removed, and two holders then each own "the" lock.

``private=True`` is for a caller keeping private state: a link planted at the lock path is
refused rather than followed to whatever it names, a parent or lock file that is not that
user's own is refused rather than trusted, and on POSIX what is created is open to the running
user alone. Windows has no mode bits to say who else may open a file, so there the permissions
of the folder it is made in keep other accounts out: put a private lock inside the user's
profile.

Entry point assumptions
-----------------------
Import-only: no CLI and no output. Standard library only. Paths come from the caller.
"""

from __future__ import annotations

import errno
import os
import stat
import sys
from pathlib import Path
from types import TracebackType
from typing import NamedTuple


class _Facts(NamedTuple):
    """What a private lock asks about a file or a folder, however the platform answers."""

    #: The file type and permission bits, as ``stat`` packs them.
    mode: int
    #: How many names it has.
    links: int
    #: A symlink, or any other Windows reparse point, such as a junction.
    is_link: bool
    is_ours: bool
    #: Whether its mode lets other accounts in. Never so on Windows, which has no such bits.
    is_shared: bool


# An ``if``, not a module-level assert: mypy can check this file once per platform (win32,
# linux and darwin), and an assert would hide every name below it from the other passes.
if sys.platform == "win32":  # pragma: only-on win32
    import ctypes
    import msvcrt
    from ctypes import wintypes

    #: What ``private=True`` makes a missing parent with: here, the permissions of the folder
    #: above. Python turns 0o700 into a list naming the file account, SYSTEM, and Administrators, and
    #: a folder an elevated run makes is owned by Administrators, so that list would shut the
    #: same user's ordinary runs out for good.
    _PRIVATE_DIR_MODE = 0o777

    #: A probe needs only read access; LockFile accepts a read-only handle.
    _OPEN_PROBE = os.O_RDONLY

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    #: What Python's own open shares: reading and writing, so contention is the lock's to
    #: decide, but not deleting, so the file keeps its name while a holder has it open.
    _SHARE_READ_WRITE = 0x1 | 0x2
    _OPEN_EXISTING = 3
    _OPEN_ALWAYS = 4
    #: Open a link itself, for the check on the descriptor to refuse, not what it leads to.
    _FLAG_OPEN_REPARSE_POINT = 0x00200000
    #: Without this Windows opens no folder, and so could not say that it is one.
    _FLAG_BACKUP_SEMANTICS = 0x02000000
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x1
    _TOKEN_QUERY = 0x0008
    _TOKEN_USER = 1
    #: Room for a TOKEN_USER: a pointer, the attributes, and the SID, 68 bytes at most.
    _TOKEN_USER_ROOM = 256
    #: The Administrators group, which owns whatever a program run as administrator makes.
    _ADMINISTRATORS_SID = "S-1-5-32-544"

    def _try_lock(fd: int) -> bool:
        """Lock the file's first byte without waiting; False when another handle holds it.

        ``msvcrt.locking`` locks from the CURRENT position, so the position is reset first.
        Locking past the end of an empty file is allowed, and contention raises EACCES.
        """
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno == errno.EACCES:
                return False
            raise
        return True

    def _unlock(fd: int) -> None:
        """Release the byte :func:`_try_lock` locked."""
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

    def _check(done: int) -> None:
        """Raise what Windows says went wrong when a call answers 0."""
        if not done:
            raise ctypes.WinError(ctypes.get_last_error())

    def _open_itself(path: Path, access: int, disposition: int) -> int:
        """A descriptor on *path* itself, whether file, folder, or link; none is followed.

        No child process inherits it. OSError, by its usual subclass, when Windows refuses.
        """
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # Spelled out because ctypes takes a result for a C int, which cuts a handle short.
        kernel32.CreateFileW.restype = ctypes.c_void_p
        kernel32.CreateFileW.argtypes = (
            wintypes.LPCWSTR,
            *(wintypes.DWORD,) * 2,
            ctypes.c_void_p,
            *(wintypes.DWORD,) * 2,
            wintypes.HANDLE,
        )
        handle = kernel32.CreateFileW(
            os.fspath(path),
            access,
            _SHARE_READ_WRITE,
            None,
            disposition,
            _FLAG_OPEN_REPARSE_POINT | _FLAG_BACKUP_SEMANTICS,
            None,
        )
        if handle == _INVALID_HANDLE:
            code = ctypes.get_last_error()
            # The fourth argument is Windows' own code, from which Python picks the errno
            # and the subclass (FileNotFoundError, say).
            raise OSError(0, ctypes.FormatError(code), str(path), code)
        writable = os.O_RDWR if access & _GENERIC_WRITE else os.O_RDONLY
        try:
            return msvcrt.open_osfhandle(handle, writable | os.O_NOINHERIT)
        except BaseException:
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle(handle)
            raise

    def _sid_text(sid: ctypes.c_void_p) -> str:
        """The account identifier *sid* points at, written out (``S-1-5-...``)."""
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.ConvertSidToStringSidW.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        text = ctypes.c_void_p()
        _check(advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)))
        try:
            return ctypes.wstring_at(text)
        finally:
            _local_free(text)

    def _local_free(memory: ctypes.c_void_p) -> None:
        """Give back what a Windows call allocated for its answer."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
        kernel32.LocalFree.restype = ctypes.c_void_p
        kernel32.LocalFree(memory)

    def _owner_sid(fd: int) -> str:
        """The account that owns the open file or folder *fd*."""
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.GetSecurityInfo.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.DWORD,
            *(ctypes.c_void_p,) * 5,
        )
        file_sid, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
        # Unlike the calls _check serves, this one answers with the error code itself.
        code = advapi32.GetSecurityInfo(
            msvcrt.get_osfhandle(fd),
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION,
            ctypes.byref(file_sid),
            None,
            None,
            None,
            ctypes.byref(descriptor),
        )
        if code:
            raise ctypes.WinError(code)
        try:
            return _sid_text(file_sid)
        finally:
            _local_free(descriptor)

    def _user_sid() -> str:
        """The account this process runs as."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        by_handle = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p)
        advapi32.OpenProcessToken.argtypes = by_handle
        # The kind of answer is an enumeration, which is as wide as a DWORD.
        advapi32.GetTokenInformation.argtypes = (*by_handle, *by_handle[1:])
        token = wintypes.HANDLE()
        this = kernel32.GetCurrentProcess()
        _check(advapi32.OpenProcessToken(this, _TOKEN_QUERY, ctypes.byref(token)))
        try:
            held = ctypes.create_string_buffer(_TOKEN_USER_ROOM)
            size = wintypes.DWORD()
            _check(
                advapi32.GetTokenInformation(
                    token, _TOKEN_USER, held, len(held), ctypes.byref(size)
                )
            )
            # A TOKEN_USER starts with a pointer to the SID, which is in *held* too.
            return _sid_text(ctypes.c_void_p.from_buffer(held))
        finally:
            kernel32.CloseHandle(token)

    def _open_private(path: Path, *, create: bool) -> int:
        """Open the lock file for a private lock, or for a probe unless *create*.

        A link is refused as O_NOFOLLOW refuses one on POSIX: with ELOOP, and unfollowed.
        """
        if create:
            fd = _open_itself(path, _GENERIC_READ | _GENERIC_WRITE, _OPEN_ALWAYS)
        else:
            fd = _open_itself(path, _GENERIC_READ, _OPEN_EXISTING)
        try:
            if _is_reparse_point(os.fstat(fd)):
                raise OSError(errno.ELOOP, "private lock file is a link", str(path))
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _is_reparse_point(info: os.stat_result) -> bool:
        """Whether *info* is of a symlink, a junction, or another of Windows' stand-ins."""
        return bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    def _file_facts(fd: int) -> _Facts:
        """What the open *fd* is.

        The Administrators group counts as this user: it owns the lock this user's own
        elevated run made, and whoever is in it can open or replace any file regardless.
        """
        info = os.fstat(fd)
        return _Facts(
            mode=info.st_mode,
            links=info.st_nlink,
            is_link=_is_reparse_point(info),
            is_ours=_owner_sid(fd) in (_user_sid(), _ADMINISTRATORS_SID),
            is_shared=False,
        )

    def _dir_facts(path: Path) -> _Facts:
        """What is at *path* itself."""
        fd = _open_itself(path, _GENERIC_READ, _OPEN_EXISTING)
        try:
            return _file_facts(fd)
        finally:
            os.close(fd)

else:  # pragma: only-on posix
    import fcntl

    #: What ``private=True`` makes a missing parent with: open to this user alone.
    _PRIVATE_DIR_MODE = 0o700

    #: Read-only, and never blocking in open() on a FIFO planted where the lock file should be.
    _OPEN_PROBE = os.O_RDONLY | os.O_NONBLOCK

    def _try_lock(fd: int) -> bool:
        """Take ``flock`` without waiting; False when another open file holds it."""
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(fd: int) -> None:
        """Release the ``flock`` :func:`_try_lock` took."""
        fcntl.flock(fd, fcntl.LOCK_UN)

    def _euid() -> int:
        """This process's effective user: the user a private lock's files must belong to."""
        return os.geteuid()

    def _open_private(path: Path, *, create: bool) -> int:
        """Open the lock file for a private lock, or for a probe unless *create*."""
        flags = _OPEN_LOCK if create else _OPEN_PROBE
        return os.open(path, flags | os.O_NOFOLLOW, _PRIVATE_FILE_MODE)

    def _facts(info: os.stat_result) -> _Facts:
        """What *info* says of the file or folder it was read from."""
        return _Facts(
            mode=info.st_mode,
            links=info.st_nlink,
            is_link=stat.S_ISLNK(info.st_mode),
            is_ours=info.st_uid == _euid(),
            is_shared=bool(info.st_mode & _SHARED_BITS),
        )

    def _file_facts(fd: int) -> _Facts:
        """What the open *fd* is."""
        return _facts(os.fstat(fd))

    def _dir_facts(path: Path) -> _Facts:
        """What is at *path* itself, a link there not followed."""
        return _facts(os.lstat(path))


class Lock:
    """A held lock. Leave the ``with`` block, or call :meth:`release`, to drop it."""

    def __init__(self, fd: int) -> None:
        """Wrap *fd*, an open descriptor this process has already locked."""
        self._fd: "int | None" = fd

    def release(self) -> None:
        """Drop the lock if still held. The descriptor is closed even when unlocking raises."""
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> Lock:
        """Return the lock itself, already held."""
        return self

    def __exit__(
        self,
        exc_type: "type[BaseException] | None",
        exc: "BaseException | None",
        traceback: "TracebackType | None",
    ) -> None:
        """Release on the way out, whether or not the block raised."""
        self.release()


#: The lock file's mode when :func:`acquire` creates it, unless the caller asks for another.
_DEFAULT_MODE = 0o644
#: The mode ``private=True`` creates the lock file with.
_PRIVATE_FILE_MODE = 0o600
#: The group and other permission bits, none of which a private directory may carry.
_SHARED_BITS = 0o077
#: Take: read-write, creating the file when absent; never block on a FIFO or acquire a ctty.
_OPEN_LOCK = (
    os.O_RDWR | os.O_CREAT | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
)


def acquire(
    path: Path, *, mode: "int | None" = None, private: bool = False
) -> "Lock | None":
    """Take the lock on *path* without waiting; None when another holder has it.

    Creates *path* and its parent directories when absent, the file with *mode* (0o644 when
    omitted, less the umask; an existing file keeps its own). Any failure other than
    contention (an unwritable directory, a path that is a directory) raises OSError after the
    descriptor is closed, so a failed attempt holds nothing open.

    *private* refuses a link at *path* with an OSError (ELOOP on Linux, macOS, and Windows; the
    errno is the platform's), creates the file 0o600 and each missing parent 0o700 (less the umask;
    an existing parent keeps its mode), and refuses with OSError a parent that someone else
    put in its place first, or an existing lock file that is not this user's own regular file
    with a single link. It sets the mode itself, so ANY *mode* beside it, even 0o644, raises
    ValueError. On Windows there are no such modes: what it creates takes the permissions of
    the folder it is in, which decide who else may open the file.
    """
    if private and mode is not None:
        raise ValueError("private=True sets the lock file's mode; do not pass mode too")
    if private:
        _make_private_dirs(path.parent)
        fd = _open_private(path, create=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, _OPEN_LOCK, _DEFAULT_MODE if mode is None else mode)
    try:
        if private:
            _refuse_unless_own_file(fd, path)
        held = _try_lock(fd)
    except BaseException:
        os.close(fd)
        raise
    if not held:
        os.close(fd)
        return None
    return Lock(fd)


def _make_private_dirs(path: Path) -> None:
    """Create *path* and each missing parent ``_PRIVATE_DIR_MODE``, keeping an existing one.

    One at a time, because ``mkdir(parents=True)`` gives the parents it makes the default
    mode rather than the one asked for. A parent found missing that someone else creates
    before this mkdir does is accepted only as this user's own private directory (see
    :func:`_refuse_unless_own_dir`); without that, another user's directory, or a symlink,
    planted in the gap would silently stand in for the private one.
    """
    missing: list[Path] = []
    directory = path
    # Ends at the root at the latest, which always exists (guard avoids infinite loop).
    while not directory.exists():
        missing.append(directory)
        if directory.parent == directory:
            break
        directory = directory.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, _PRIVATE_DIR_MODE)
        except FileExistsError:
            _refuse_unless_own_dir(directory)


def _refuse_unless_own_dir(directory: Path) -> None:
    """Raise OSError unless *directory* is a real directory, ours, closed to everyone else.

    Its exact mode cannot be demanded, since what this process makes is 0o700 less the umask;
    no group or other bit at all is the property that matters.
    """
    found = _dir_facts(directory)
    # A junction is a directory by its mode, so being a link is asked on its own.
    if found.is_link or not stat.S_ISDIR(found.mode):
        reason = "is not a real directory"
    elif not found.is_ours:
        reason = "is owned by another user"
    elif found.is_shared:
        reason = "is open to other users"
    else:
        return
    raise OSError(errno.EPERM, f"private lock parent {reason}", str(directory))


def _refuse_unless_own_file(fd: int, path: Path) -> None:
    """Raise OSError unless *fd* is a regular file this user owns, with a single link.

    Read from the open descriptor, so it describes the very file about to be locked. Another
    user's file, or a hard link to one they can open, would let them hold the lock forever.
    A link never gets here: :func:`_open_private` has refused it.
    """
    found = _file_facts(fd)
    if not stat.S_ISREG(found.mode):
        reason = "is not a regular file"
    elif not found.is_ours:
        reason = "is owned by another user"
    elif found.links > 1:
        reason = "has more than one link"
    elif found.is_shared:
        reason = "is open to other users"
    else:
        return
    raise OSError(errno.EPERM, f"private lock file {reason}", str(path))


def is_held(path: Path, *, private: bool = False) -> bool:
    """Whether another holder has the lock on *path*, asked without waiting or creating it.

    An absent file is free, because every holder creates it. The probe takes the lock and lets
    it go at once, so it can briefly contend with a real :func:`acquire`, which then returns
    None: the same answer as losing to any other holder. An existing file that cannot be opened
    raises OSError, since whether it is held is then unknown.

    *private* refuses with OSError a link at *path*, even one naming nothing (ELOOP on Linux,
    macOS, and Windows), and an existing file that is not this user's own regular file with a
    single link.
    """
    try:
        fd = (
            _open_private(path, create=False) if private else os.open(path, _OPEN_PROBE)
        )
    except FileNotFoundError:
        return False
    try:
        if private:
            _refuse_unless_own_file(fd, path)
        if not _try_lock(fd):
            return True
        _unlock(fd)
        return False
    finally:
        os.close(fd)

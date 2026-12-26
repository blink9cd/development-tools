"""Capture a confined child's output under a limit on how much of it is held.

Private to ``bounded_run``: it sits in that tool's own ``src/`` folder, so nothing outside the
tool folder imports it. Its name carries the tool's prefix, so it cannot shadow another tool's
module on ``sys.path``.

Why there is a limit
--------------------
``Popen.communicate`` holds everything a child prints. A child worth confining is one that may
do anything it still can, and printing is one such thing: two hundred megabytes take it under a
second, and cost the caller more than three times that. So a run whose command goes through
:data:`CONFINER` is read by a :class:`CappedChild`, which stops the child at the limit and
raises :class:`OutputLimitExceeded`. Any other run is read by ``communicate``, as before.

Entry point assumptions
-----------------------
Imported by ``bounded_run`` and this ``src/``'s siblings alone. Standard library only.
"""

from __future__ import annotations

import contextlib
import io
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from typing import IO, Any, Optional, Union, cast

#: The program that confines a command on macOS. A command that names it is a confined one,
#: whatever wraps it (``nice``, ``caffeinate``).
CONFINER = "/usr/bin/sandbox-exec"

#: The most a confined child may print, both streams together. The longest output found in 1,562
#: steps of real confined builds is 65 MiB (one C++ library's build, twice), the next longest
#: under 1 MiB, and a fuzzing harness or its engine prints at most a few.
CONFINED_OUTPUT_BYTES = 256 << 20

#: How much of each stream's end an :class:`OutputLimitExceeded` carries.
KEPT_BYTES = 64 << 10

#: Seconds allowed for the pipes to close after the tree kill, and then for the reap.
GRACE_SECONDS = 5.0

_READ_BYTES = 64 << 10

_Output = Optional[Union[str, bytes]]


class OutputLimitExceeded(subprocess.SubprocessError, OSError):
    """The child printed more than *limit* bytes, and its tree was killed for it.

    Carries the argv as *cmd*, the *limit*, and the last ``KEPT_BYTES`` of each stream as
    ``output``/``stdout`` and ``stderr``. Never a ``TimeoutExpired``, which callers read as a
    hang. It is an ``OSError`` as well as a ``SubprocessError``, since a caller that expects a
    run to fail names one or the other, and to both it is a run that gave no result. As an
    ``OSError`` it has no ``errno``, and its ``strerror`` is the message.
    """

    def __init__(
        self,
        cmd: Sequence[str],
        limit: int,
        output: _Output = None,
        stderr: _Output = None,
    ) -> None:
        """Record the run that was stopped and the end of what it printed."""
        # Never the command: it can be long, and hold paths, so it stays in ``cmd``.
        super().__init__(
            None,
            f"the command printed more than its output limit of {limit} bytes "
            "and was killed",
        )
        self.cmd = list(cmd)
        self.limit = limit
        self.output = output
        self.stderr = stderr

    def __str__(self) -> str:
        """Name the limit, without the ``[Errno None]`` an ``OSError`` would put first."""
        return str(self.strerror)

    @property
    def stdout(self) -> _Output:
        """The end of the captured stdout: an alias for ``output``."""
        return self.output


def output_limit(argv: Sequence[str]) -> int | None:
    """The most *argv* may print, in bytes, or None when it is not a confined command."""
    return CONFINED_OUTPUT_BYTES if CONFINER in argv else None


class CappedChild:
    """A started child's ``communicate``, holding at most *limit* bytes of its output.

    It stands in for the ``Popen`` in the timed wait (``boundedrun_drain``) and keeps that
    method's contract: a ``TimeoutExpired`` loses nothing, and the call may be made again. One
    thread reads each pipe, on every platform, so neither can fill while the other is read.
    """

    def __init__(
        self,
        proc: subprocess.Popen[Any],
        argv: Sequence[str],
        limit: int,
        kill_tree_fn: Callable[[int], None],
    ) -> None:
        """Nothing is read until the first :meth:`communicate`."""
        self.pid = proc.pid
        self.kept = (bytearray(), bytearray())
        self._proc = proc
        self._argv = argv
        self._limit = limit
        self._kill_tree = kill_tree_fn
        self._changed = threading.Condition()
        self._reading = 0
        self._started = False
        self._over = False

    def communicate(
        self,
        input: _Output = None,  # noqa: A002 - the name Popen.communicate gives it
        timeout: float | None = None,
    ) -> tuple[Any, Any]:
        """Both streams once they close and the child is reaped, as ``Popen`` gives them.

        Raises ``TimeoutExpired`` when that takes longer than *timeout*, and
        :class:`OutputLimitExceeded`, the tree killed, once more than the limit was printed.
        """
        deadline = time.monotonic() + (0.0 if timeout is None else timeout)
        if not self._started:
            self._started = True
            self._start(input)
        closed = self._wait(deadline)
        if self._over:
            self._stop()
            raise OutputLimitExceeded(
                self._argv, self._limit, *self._streams(KEPT_BYTES)
            )
        if not closed:
            raise subprocess.TimeoutExpired(list(self._argv), timeout or 0.0)
        self._proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        stdout, stderr = self._streams(None)
        return stdout, stderr

    def _start(self, data: _Output) -> None:
        """Start a reader for each pipe there is, and a writer when the child is fed."""
        jobs: list[threading.Thread] = []
        for pipe, kept in zip((self._proc.stdout, self._proc.stderr), self.kept):
            if pipe is not None:
                self._reading += 1
                jobs.append(
                    threading.Thread(target=self._read, args=(pipe, kept), daemon=True)
                )
        if self._proc.stdin is not None:
            jobs.append(threading.Thread(target=self._feed, args=(data,), daemon=True))
        for job in jobs:
            job.start()

    def _feed(self, data: _Output) -> None:
        """Write *data* to the child and close its stdin; a child that stopped reading is fine."""
        pipe = cast("IO[Any]", self._proc.stdin)
        with contextlib.suppress(BrokenPipeError):
            if data:
                pipe.write(data)
        with contextlib.suppress(BrokenPipeError):
            pipe.close()

    def _read(self, pipe: IO[Any], kept: bytearray) -> None:
        """Read *pipe* to its end into *kept*, or past it once the limit is reached."""
        # A text pipe's own buffer: the limit is on bytes, and decoding waits for the end.
        source = cast(
            io.BufferedReader,
            pipe.buffer if isinstance(pipe, io.TextIOWrapper) else pipe,
        )
        try:
            while data := source.read1(_READ_BYTES):
                self._take(kept, data)
        finally:
            pipe.close()
            with self._changed:
                self._reading -= 1
                self._changed.notify_all()

    def _take(self, kept: bytearray, data: bytes) -> None:
        """Hold *data*, or, when there is no room for it, say so and hold no more."""
        with self._changed:
            held = len(self.kept[0]) + len(self.kept[1])
            if self._over or held + len(data) > self._limit:
                self._over = True
                self._changed.notify_all()
            else:
                kept += data

    def _wait(self, deadline: float) -> bool:
        """Whether both pipes closed by *deadline*; it returns at once when the limit is hit."""
        with self._changed:
            while self._reading and not self._over:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._changed.wait(left)
            return not self._reading

    def _stop(self) -> None:
        """Kill the tree, let the pipes close, and reap the child, each for a bounded time.

        A kill that did not work leaves the readers discarding what still comes, so the child
        cannot fill the memory it was stopped for.
        """
        if self._proc.returncode is None:
            self._kill_tree(self.pid)
        with self._changed:
            self._changed.wait_for(lambda: not self._reading, GRACE_SECONDS)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._proc.wait(timeout=GRACE_SECONDS)

    def _streams(self, last: int | None) -> tuple[_Output, _Output]:
        """What was read of each stream, or its *last* bytes, as the ``Popen`` was asked for it."""
        found: list[_Output] = []
        for pipe, kept in zip((self._proc.stdout, self._proc.stderr), self.kept):
            data = kept if last is None else kept[-last:]
            if pipe is None:
                found.append(None)
            elif isinstance(pipe, io.TextIOWrapper):
                text = data.decode(pipe.encoding, pipe.errors or "strict")
                # As Popen reads a text pipe: every line ending is one newline.
                found.append(text.replace("\r\n", "\n").replace("\r", "\n"))
            else:
                found.append(bytes(data))
            kept.clear()
        return found[0], found[1]

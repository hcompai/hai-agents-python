"""Machine-wide desktop claim: at most one process drives this machine's mouse and keyboard at a time."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from .killswitch import STOP_PATH

LOCK_PATH = STOP_PATH.parent / "desktop.lock"
# Covers a previous agent process that is still shutting down.
CLAIM_GRACE_S = 10.0
CLAIM_POLL_S = 0.1

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        with contextlib.suppress(OSError):
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


class DesktopBusyError(RuntimeError):
    """Another process is driving this machine's desktop."""


_process_lock = threading.Lock()
_holders = 0
_fd: int | None = None


def _claim_for_process() -> bool:
    global _holders, _fd
    with _process_lock:
        if _holders == 0:
            LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
            if not _try_lock(fd):
                os.close(fd)
                return False
            _fd = fd
        _holders += 1
        return True


def _release_for_process() -> None:
    global _holders, _fd
    with _process_lock:
        _holders -= 1
        if _holders == 0 and _fd is not None:
            _unlock(_fd)
            os.close(_fd)
            _fd = None


def held_here() -> bool:
    """Whether this process holds the desktop."""
    return _holders > 0


class DesktopClaim:
    """One bridge's share of this process's desktop lock; bridges in one process share it, other processes wait."""

    def __init__(self) -> None:
        self._held = False
        self._lock = threading.Lock()
        self._expiry: threading.Timer | None = None

    async def acquire(self, stop: asyncio.Event) -> bool:
        """Wait up to CLAIM_GRACE_S for the desktop; False when ``stop`` fires first, DesktopBusyError on timeout."""
        deadline = time.monotonic() + CLAIM_GRACE_S
        while not _claim_for_process():
            if stop.is_set():
                return False
            if time.monotonic() >= deadline:
                raise DesktopBusyError(
                    "another agent is driving this desktop; wait for it to finish or stop it with `holo local stop`"
                )
            with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
                await asyncio.wait_for(stop.wait(), CLAIM_POLL_S)
        self._held = True
        return True

    def try_acquire(self) -> bool:
        """Take the desktop now unless another process holds it; once taken, it is held until released."""
        with self._lock:
            self._disarm()
            if not self._held:
                self._held = _claim_for_process()
            return self._held

    def release_after(self, seconds: float) -> None:
        """Release the desktop `seconds` from now, unless taken again first."""
        with self._lock:
            self._disarm()
            if self._held:
                self._expiry = threading.Timer(seconds, self._expire)
                self._expiry.daemon = True
                self._expiry.start()

    def release(self) -> None:
        with self._lock:
            self._disarm()
            self._release()

    def _expire(self) -> None:
        with self._lock:
            if self._expiry is threading.current_thread():
                self._expiry = None
                self._release()

    def _disarm(self) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None

    def _release(self) -> None:
        if self._held:
            self._held = False
            _release_for_process()


@contextlib.contextmanager
def held(path: Path, timeout: float) -> Iterator[None]:
    """Hold the lock on `path`, waiting up to `timeout` seconds while anyone else holds it, then going on without it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + timeout
    locked = False
    try:
        while not (locked := _try_lock(fd)) and time.monotonic() < deadline:
            time.sleep(CLAIM_POLL_S)
        yield
    finally:
        if locked:
            _unlock(fd)
        os.close(fd)

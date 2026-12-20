# SPDX-License-Identifier: GPL-3.0-or-later
"""Exclusive hardware ownership shared by diagnostics and the driver facade.

Contention raises RadioInUseError. Filesystem and platform errors propagate
to the caller, which handles them at the radio or bring-up boundary.
"""

import os
import stat
import sys
from pathlib import Path

from ..config import DEFAULT_CONFIG_PATH
from .errors import RadioInUseError

if os.name == "posix":
    import fcntl

DEFAULT_RADIO_LOCK_PATH = DEFAULT_CONFIG_PATH.with_name("radio.lock")
SYSTEM_RADIO_LOCK_PATH = Path("/run/smartfire-radio/radio.lock")
USE_SHARED_LOCK = sys.platform == "linux"
SHARED_LOCK_MODE = 0o640
PRIVATE_LOCK_DIRECTORY_MODE = 0o700
PRIVATE_LOCK_MODE = 0o600
GROUP_OR_OTHER_WRITE = stat.S_IWGRP | stat.S_IWOTH


class RadioLock:
    """Keep the lock inode in place across sessions."""

    def __init__(self, path: Path | None = None, *, require_shared: bool = False) -> None:
        self.path = path
        self.require_shared = require_shared
        self._fd: int | None = None

    def acquire(self) -> None:
        """Acquire the lock without waiting, keeping an existing acquisition."""
        if self._fd is not None:
            return
        if os.name != "posix":
            raise OSError("hardware radio locking requires POSIX")
        fd = self._open()
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("radio lock is not a regular file")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise RadioInUseError("radio in use by another smartfire process") from exc
        except BaseException:
            # The lock owns the descriptor only after flock succeeds.
            os.close(fd)
            raise
        self._fd = fd

    def _open(self) -> int:
        if self.path is None and USE_SHARED_LOCK:
            try:
                return self._open_shared()
            except FileNotFoundError:
                if self.require_shared:
                    raise
        # Standalone diagnostics work before the system lock is provisioned.
        path = self.path or DEFAULT_RADIO_LOCK_PATH
        path.parent.mkdir(mode=PRIVATE_LOCK_DIRECTORY_MODE, parents=True, exist_ok=True)
        path.parent.chmod(PRIVATE_LOCK_DIRECTORY_MODE)
        return os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, PRIVATE_LOCK_MODE)

    @staticmethod
    def _open_shared() -> int:
        # The installer provisions an immutable lock path in a root-owned directory.
        # Linux permits exclusive flock on read-only descriptors, so even read access is restricted.
        parent = SYSTEM_RADIO_LOCK_PATH.parent.lstat()
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != 0 or parent.st_mode & GROUP_OR_OTHER_WRITE:
            raise PermissionError("unsafe system radio lock directory")
        fd = os.open(SYSTEM_RADIO_LOCK_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            entry = os.fstat(fd)
            if not stat.S_ISREG(entry.st_mode) or entry.st_uid != 0 or stat.S_IMODE(entry.st_mode) != SHARED_LOCK_MODE:
                raise PermissionError("unsafe system radio lock")
        except BaseException:
            # Never leak even a descriptor that fails the ownership checks.
            os.close(fd)
            raise
        return fd

    def close(self) -> None:
        """Release the lock and close its descriptor if held."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

# SPDX-License-Identifier: GPL-3.0-or-later
"""Own the web listener's Unix socket path until the server closes."""

from __future__ import annotations

import os
import socket
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from ..local_socket import PRIVATE_FILE_MODE, remove_stale_socket, socket_lock_path


@contextmanager
def bind_unix_socket(listener: socket.socket, path: Path) -> Iterator[None]:
    """Bind a private listener and unlink its own socket on exit."""
    # Keep the loopback TCP mode importable on systems without flock.
    import fcntl

    lock_path = socket_lock_path(path)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, PRIVATE_FILE_MODE)
    try:
        lock = os.fstat(fd)
        if not stat.S_ISREG(lock.st_mode) or lock.st_uid != os.geteuid():
            raise OSError("invalid web socket lock")
        # Serialize startup and cleanup so another instance cannot remove our
        # socket between bind and listen.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        remove_stale_socket(path, label="web")
        listener.bind(str(path))
        entry = path.lstat()
        try:
            # TCPServer activates the listener after this context is entered.
            path.chmod(PRIVATE_FILE_MODE)
            yield
        finally:
            with suppress(FileNotFoundError):
                current = path.lstat()
                if (current.st_dev, current.st_ino) == (entry.st_dev, entry.st_ino):
                    path.unlink()
    finally:
        os.close(fd)

# SPDX-License-Identifier: GPL-3.0-or-later
"""Share Unix listener path handling without coupling the web and radio tiers.

Path and socket errors propagate to the listener's startup error handler.
"""

import errno
import os
import socket
import stat
from pathlib import Path

STALE_PROBE_TIMEOUT_S = 0.5
MAX_UNIX_PATH_BYTES = 103  # Fits sockaddr_un with a trailing NUL on macOS and Linux.
MAX_TCP_PORT = 65535
PRIVATE_FILE_MODE = 0o600


def socket_lock_path(path: Path) -> Path:
    """Return the sibling lock path used to serialize listener startup and cleanup."""
    return path.with_name(path.name + ".lock")


def remove_stale_socket(path: Path, *, label: str) -> None:
    """Remove an owned socket only after the kernel reports no listener."""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(entry.st_mode) or entry.st_uid != os.geteuid():
        raise OSError(f"{label} socket path is occupied")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(STALE_PROBE_TIMEOUT_S)
        if probe.connect_ex(str(path)) != errno.ECONNREFUSED:
            raise OSError(f"{label} socket path is in use")
    path.unlink()

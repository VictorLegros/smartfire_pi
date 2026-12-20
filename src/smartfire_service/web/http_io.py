# SPDX-License-Identifier: GPL-3.0-or-later
"""Socket reads with an absolute HTTP deadline."""

import io
import socket
import time
from typing import Any

CONTENT_TYPE = "Content-Type"
CONTENT_LENGTH = "Content-Length"
CONNECTION = "Connection"
HOST_HEADER = "Host"
APPLICATION_JSON = "application/json"
IMAGE_JPEG = "image/jpeg"


def remaining(deadline: float) -> float:
    """Return the remaining time or raise TimeoutError at the deadline."""
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


class DeadlineReader(io.RawIOBase):
    """Bound each receive by the remaining time, even inside a buffered read."""

    def __init__(self, connection: socket.socket, deadline: float) -> None:
        super().__init__()
        self.connection = connection
        self.deadline = deadline

    def readable(self) -> bool:
        """Report that the raw stream supports reads."""
        return True

    def readinto(self, b: Any) -> int:
        """Read into the supplied buffer within the original deadline."""
        self.connection.settimeout(remaining(self.deadline))
        return self.connection.recv_into(b)

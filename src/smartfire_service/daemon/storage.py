# SPDX-License-Identifier: GPL-3.0-or-later
"""Persist private restart state and a bounded, profile-free request audit.

I/O and invalid saved state errors propagate to the supervisor, which reports
them in logs or status and decides when a write must be retried.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from smartfire import FireplaceState

from ..local_socket import PRIVATE_FILE_MODE
from ..protocol import encode_line, json_object, reject_constant

AUDIT_LIMIT = 1024 * 1024
AUDIT_BACKUPS = 3
AUDIT_FILE_MODE = 0o640
STATE_VERSION = 2
STATE_LIMIT = 8192
STATE_FIELDS = frozenset(asdict(FireplaceState()))


def timestamp() -> str:
    """Return a UTC display timestamp with second precision."""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@contextmanager
def exclusive_file(path: Path) -> Iterator[None]:
    """Hold a nonblocking exclusive lock on a regular file."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, PRIVATE_FILE_MODE)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("invalid ownership lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Saved:
    """Hold the last commanded state and its wall-clock timestamp."""

    state: FireplaceState | None = None
    commanded_at: str | None = None

    @classmethod
    def read(cls, stream: TextIO) -> Saved:
        """Validate and load one persisted state record."""
        data = stream.read(STATE_LIMIT + 1)
        if len(data) > STATE_LIMIT:
            raise ValueError("saved state exceeds size limit")
        value = json.loads(data, object_pairs_hook=json_object, parse_constant=reject_constant)
        keys = {"v", "state", "on", "updated_at", "commanded_at"}
        if (
            not isinstance(value, dict)
            or set(value) != keys
            or type(value["v"]) is not int
            or value["v"] != STATE_VERSION
            or type(value["on"]) is not bool
        ):
            raise ValueError("invalid state record version or ON flag")
        for stamp in (value["updated_at"], value["commanded_at"]):
            if stamp is not None and (not isinstance(stamp, str) or datetime.fromisoformat(stamp).tzinfo is None):
                raise ValueError("invalid display time")
        data = value["state"]
        state = None
        if data is not None:
            if not isinstance(data, dict) or set(data) != STATE_FIELDS:
                raise ValueError("invalid saved fireplace state")
            state = FireplaceState(**data)
            if state.thermostat or (state.power and state.flame == 0):
                raise ValueError("saved state could not have been transmitted")
        power = state is not None and state.power
        if power != value["on"]:
            raise ValueError("saved state is inconsistent")
        return cls(state, value["commanded_at"])


class Storage:
    """Store the last command durably and append to a bounded audit log."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.state_path = directory / "state.json"
        self.audit_path = directory / "audit.jsonl"
        self._saved: Saved | None = Saved()

    def load(self) -> Saved:
        """Load the private state file or return an empty snapshot when absent."""
        try:
            fd = os.open(self.state_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            self._saved = Saved()
            return self._saved
        with os.fdopen(fd, encoding="utf-8") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != PRIVATE_FILE_MODE:
                raise ValueError("invalid saved state file")
            self._saved = Saved.read(stream)
        return self._saved

    def save(self, snapshot: Saved, at: str) -> None:
        """Persist a changed state by replacing and syncing the state file."""
        if self._saved is not None and snapshot.state == self._saved.state:
            return
        payload = {
            "v": STATE_VERSION,
            **asdict(snapshot),
            "on": snapshot.state is not None and snapshot.state.power,
            "updated_at": at,
        }
        # A failure after rename leaves the on-disk snapshot changed but its durability unknown.
        self._saved = None
        fd, name = tempfile.mkstemp(dir=self.directory, prefix=".state-", suffix=".tmp")
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), PRIVATE_FILE_MODE)
                stream.write(encode_line(payload))
                stream.flush()
                os.fsync(stream.fileno())
            temp.replace(self.state_path)
            dir_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            with suppress(FileNotFoundError):
                temp.unlink()
        self._saved = snapshot

    def _open_audit(self) -> int:
        fd = os.open(
            self.audit_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, AUDIT_FILE_MODE
        )
        try:
            mode = os.fstat(fd).st_mode
            if not stat.S_ISREG(mode):
                raise OSError("invalid audit file")
            if stat.S_IMODE(mode) != AUDIT_FILE_MODE:
                os.fchmod(fd, AUDIT_FILE_MODE)
        except BaseException:
            # Ownership passes to the caller only after all descriptor checks succeed.
            os.close(fd)
            raise
        return fd

    def audit(self, entry: dict[str, object]) -> None:
        """Append one audit record, rotating the log at its size limit."""
        line = encode_line(entry)
        fd = self._open_audit()
        try:
            rollover = os.fstat(fd).st_size + len(line) > AUDIT_LIMIT
            if not rollover:
                self._append(fd, line)
        finally:
            os.close(fd)
        if rollover:
            self._rotate()
            fd = self._open_audit()
            try:
                self._append(fd, line)
            finally:
                os.close(fd)

    @staticmethod
    def _append(fd: int, line: bytes) -> None:
        if os.write(fd, line) != len(line):
            raise OSError("short audit write")

    def _rotate(self) -> None:
        for index in range(AUDIT_BACKUPS, 0, -1):
            previous = self.audit_path if index == 1 else self._backup(index - 1)
            with suppress(FileNotFoundError):
                previous.replace(self._backup(index))

    def _backup(self, index: int) -> Path:
        return self.audit_path.with_name(f"{self.audit_path.name}.{index}")

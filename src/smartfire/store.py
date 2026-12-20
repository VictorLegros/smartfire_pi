# SPDX-License-Identifier: GPL-3.0-or-later
"""Local, private storage for the learned remote profile and the last known fireplace state.

The profile is a secret (it lets anyone forge commands): the file is created 0600 in a 0700
directory, written through a unique temporary file, fsynced, and atomically renamed (SD cards and
power loss: never leave a half-written profile).
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .proflame2.layout import BAND_MAX_HZ, BAND_MIN_HZ, DEFAULT_COPIES, DEFAULT_GAP_CHIPS
from .proflame2.remote import RemoteProfile
from .proflame2.state import FireplaceState

DEFAULT_PROFILE_PATH = Path.home() / ".config" / "smartfire" / "profile.json"
STATE_SOURCES = ("observed", "commanded")
_RECORD_KEYS = {"profile", "last_state", "last_state_source", "frequency_hz", "copies", "gap_chips", "updated_at"}
_TIMING_KEYS = {"copies", "gap_chips"}


@dataclass
class LearnedRecord:
    """The learned profile plus what we last knew about the fireplace."""

    profile: RemoteProfile
    last_state: FireplaceState
    last_state_source: str = "observed"  # "observed" (heard from the remote) or "commanded" (sent by us)
    frequency_hz: int | None = None
    copies: int | None = DEFAULT_COPIES
    gap_chips: int | None = DEFAULT_GAP_CHIPS
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        if self.last_state_source not in STATE_SOURCES:
            raise ValueError(f"last_state_source must be one of {STATE_SOURCES}")
        if self.frequency_hz is not None and not (
            type(self.frequency_hz) is int and BAND_MIN_HZ <= self.frequency_hz <= BAND_MAX_HZ
        ):
            raise ValueError("frequency_hz must be an int inside the fireplace band")
        # Keep measured timing for diagnostics and drift checks. The TX adapter bounds it before use.
        if self.copies is not None and type(self.copies) is not int:
            raise ValueError("copies must be an int or null")
        if self.gap_chips is not None and type(self.gap_chips) is not int:
            raise ValueError("gap_chips must be an int or null")

    def to_json(self) -> dict[str, Any]:
        """Serialize the full secret profile and state for private persistence only."""
        return {
            "profile": self.profile.to_dict(),
            "last_state": asdict(self.last_state),
            "last_state_source": self.last_state_source,
            "frequency_hz": self.frequency_hz,
            "copies": self.copies,
            "gap_chips": self.gap_chips,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> LearnedRecord:
        """Validate the record, allowing profiles with no learned timing."""
        if set(data) | _TIMING_KEYS != _RECORD_KEYS:
            raise ValueError(f"record keys must be {sorted(_RECORD_KEYS - _TIMING_KEYS)}, plus optional timing")
        timestamp = data["updated_at"]
        if not isinstance(data["last_state"], dict) or type(timestamp) not in (int, float):
            raise TypeError("malformed last_state or updated_at")
        try:
            updated_at = float(timestamp)
        except OverflowError as exc:
            raise ValueError("updated_at must be a finite timestamp") from exc
        if not math.isfinite(updated_at):
            raise ValueError("updated_at must be a finite timestamp")
        return cls(
            RemoteProfile.from_dict(data["profile"]),
            FireplaceState(**data["last_state"]),
            data["last_state_source"],
            data["frequency_hz"],
            data.get("copies"),
            data.get("gap_chips"),
            updated_at,
        )


def save_record(record: LearnedRecord, path: Path = DEFAULT_PROFILE_PATH) -> Path:
    """Atomically and privately write the record (0600 file, 0700 directory, fsynced)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    record.updated_at = time.time()
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".profile-", suffix=".tmp")  # 0600, O_EXCL
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(record.to_json(), fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    return path


def load_record(path: Path = DEFAULT_PROFILE_PATH) -> LearnedRecord:
    """Load and validate the record. Raises OSError, ValueError, TypeError or KeyError when malformed."""
    with path.open() as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise TypeError("profile file must contain a JSON object")
    return LearnedRecord.from_json(data)

# SPDX-License-Identifier: GPL-3.0-or-later
"""Strict, private serialization of learned Proflame 2 remote identities."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .layout import NIBBLE_MAX, SERIAL_BYTES, SERIAL_MAX

PROFILE_VARIANT = "legacy-7-word"
_HEX = {"serial": re.compile(r"[0-9A-F]{6}"), "nibble": re.compile(r"[0-9A-F]")}


@dataclass(frozen=True)
class RemoteProfile:
    """A learned remote: 24-bit serial plus the four per-remote ECC constants (nibbles).

    This is a secret (it lets anyone in RF range forge commands), so ``repr`` is redacted.
    """

    serial: int
    c1: int
    d1: int
    c2: int
    d2: int

    def __post_init__(self) -> None:
        for name in ("serial", "c1", "d1", "c2", "d2"):
            if type(getattr(self, name)) is not int:
                raise TypeError(f"{name} must be an int")
        if not 0 <= self.serial <= SERIAL_MAX:
            raise ValueError("serial must fit in 24 bits")
        for name in ("c1", "d1", "c2", "d2"):
            if not 0 <= getattr(self, name) <= NIBBLE_MAX:
                raise ValueError(f"{name} must be a nibble (0..15)")

    def __repr__(self) -> str:
        return self.redacted()

    def redacted(self) -> str:
        """Safe for logs: only the last serial byte."""
        return f"RemoteProfile(serial=…{self.serial.to_bytes(SERIAL_BYTES, 'big')[-1]:02X})"

    def to_dict(self) -> dict[str, str]:
        """Serialized form (stored only in the private profile file)."""
        return {
            "variant": PROFILE_VARIANT,
            "serial": f"{self.serial:06X}",
            "c1": f"{self.c1:X}",
            "d1": f"{self.d1:X}",
            "c2": f"{self.c2:X}",
            "d2": f"{self.d2:X}",
        }

    @classmethod
    def from_dict(cls, data: dict[str, str]) -> RemoteProfile:
        """Strict inverse of ``to_dict``: exact keys, exact upper-case hex, no extras."""
        expected = {"variant", "serial", "c1", "d1", "c2", "d2"}
        if set(data) != expected:
            raise ValueError(f"profile keys must be exactly {sorted(expected)}, got {sorted(data)}")
        if data["variant"] != PROFILE_VARIANT:
            raise ValueError(f"unsupported profile variant {data['variant']!r}")
        if not isinstance(data["serial"], str) or not _HEX["serial"].fullmatch(data["serial"]):
            raise ValueError("serial must be 6 upper-case hex digits")
        for key in ("c1", "d1", "c2", "d2"):
            if not isinstance(data[key], str) or not _HEX["nibble"].fullmatch(data[key]):
                raise ValueError(f"{key} must be one upper-case hex digit")
        return cls(*(int(data[k], 16) for k in ("serial", "c1", "d1", "c2", "d2")))

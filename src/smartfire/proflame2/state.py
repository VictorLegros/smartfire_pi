# SPDX-License-Identifier: GPL-3.0-or-later
"""Fireplace state, remote profile, and feature set, with strict validation at construction."""

from __future__ import annotations

from dataclasses import dataclass, fields

from .layout import LEVEL_MAX


# Validation uses ``type(x) is bool`` rather than isinstance on purpose: bool is a subclass of int,
# and we must reject True as a level and 1 as a switch (PEP 20: explicit is better than implicit).
def _check_bool(name: str, value: object) -> None:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool, got {type(value).__name__} {value!r}")


def _check_level(name: str, value: object) -> None:
    if type(value) is not int:
        raise TypeError(f"{name} must be an int, got {type(value).__name__} {value!r}")
    if not 0 <= value <= LEVEL_MAX:
        raise ValueError(f"{name} must be 0..{LEVEL_MAX}, got {value}")


@dataclass(frozen=True)
class FireplaceState:
    """Full fireplace state as carried in every Proflame 2 frame.

    ``thermostat`` exists so received frames can be represented faithfully; the transmit validator
    always rejects it (thermostat/SMART modes are unsupported).
    """

    power: bool = False
    flame: int = 0
    light: int = 0
    fan: int = 0
    front: bool = False
    aux: bool = False
    cpi: bool = False  # pilot mode: True = continuous pilot (CPI), False = intermittent (IPI)
    thermostat: bool = False

    def __post_init__(self) -> None:
        for name in ("power", "front", "aux", "cpi", "thermostat"):
            _check_bool(name, getattr(self, name))
        for name in ("flame", "light", "fan"):
            _check_level(name, getattr(self, name))

    def describe(self) -> str:
        """Human-readable one-line summary."""
        pilot = "CPI" if self.cpi else "IPI"
        mode = " THERMOSTAT" if self.thermostat else ""
        return (
            f"power={'ON' if self.power else 'OFF'} flame={self.flame} light={self.light} fan={self.fan} "
            f"front={'on' if self.front else 'off'} aux={'on' if self.aux else 'off'} pilot={pilot}{mode}"
        )


@dataclass(frozen=True)
class Features:
    """Which optional functions this fireplace has. Absent features must stay at their off value."""

    light: bool = True
    fan: bool = True
    front: bool = False
    aux: bool = False
    cpi: bool = True

    def __post_init__(self) -> None:
        for state_field in fields(self):
            _check_bool(state_field.name, getattr(self, state_field.name))

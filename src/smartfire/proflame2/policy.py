# SPDX-License-Identifier: GPL-3.0-or-later
"""Transmit validation: the fireplace-functions-only gate every outgoing state must pass (ADR 0002)."""

from __future__ import annotations

from .codec import Frame
from .remote import RemoteProfile
from .state import Features, FireplaceState


class CommandRejectedError(ValueError):
    """The requested state may not be transmitted; the message says why."""


def validate_transmit(state: FireplaceState, features: Features, *, allow_on_with_flame_zero: bool = False) -> None:
    """Raise CommandRejectedError unless ``state`` is safe and supported (types/ranges: see the model)."""
    if state.thermostat:
        raise CommandRejectedError("thermostat/SMART mode is not supported; the thermostat bit is never transmitted")
    for name, value, off in (
        ("light", state.light, 0),
        ("fan", state.fan, 0),
        ("front", state.front, False),
        ("aux", state.aux, False),
        ("cpi", state.cpi, False),
    ):
        if not getattr(features, name) and value != off:
            raise CommandRejectedError(f"this fireplace has no {name} function (configured features)")
    if state.power and state.flame == 0 and not allow_on_with_flame_zero:
        raise CommandRejectedError("power ON with flame 0 needs explicit local permission")


def encode_for_transmit(
    state: FireplaceState, profile: RemoteProfile, features: Features, *, allow_on_with_flame_zero: bool = False
) -> Frame:
    """The only way to build a frame for transmission: validate, then encode."""
    validate_transmit(state, features, allow_on_with_flame_zero=allow_on_with_flame_zero)
    return Frame.encode(state, profile)

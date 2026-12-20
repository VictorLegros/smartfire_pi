# SPDX-License-Identifier: GPL-3.0-or-later
"""Proflame 2 protocol: state model, frame encode/decode, learning, transmit validation.

The protocol description comes from John Ellinwood's SmartFire README (GPL-3.0). Learning gates and
validation rules are informed by HACS-Proflame2's documentation; no code is copied from it.
"""

from .codec import Frame, burst_chips, chips_to_bytes, ecc_byte, frame_chips
from .remote import RemoteProfile
from .state import Features, FireplaceState

__all__ = [
    "Features",
    "FireplaceState",
    "Frame",
    "RemoteProfile",
    "burst_chips",
    "chips_to_bytes",
    "ecc_byte",
    "frame_chips",
]

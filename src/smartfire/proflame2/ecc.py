# SPDX-License-Identifier: GPL-3.0-or-later
"""Error-detection algebra; wire-level nibble operations are centralized in the codec."""

from .codec import derive_cd, ecc_byte

__all__ = ["derive_cd", "ecc_byte"]

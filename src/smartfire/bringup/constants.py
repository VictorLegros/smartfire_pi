# SPDX-License-Identifier: GPL-3.0-or-later
"""Fixed Raspberry Pi header mappings and operator procedure parameters."""

from ..config import GDO_CANDIDATE_LINES

HEADER_PIN = {
    2: 3, 3: 5, 4: 7, 5: 29, 6: 31, 7: 26, 8: 24, 9: 21, 10: 19, 11: 23, 12: 32, 13: 33, 14: 8,
    15: 10, 16: 36, 17: 11, 18: 12, 19: 35, 20: 38, 21: 40, 22: 15, 23: 16, 24: 18, 25: 22, 26: 37, 27: 13,
}  # fmt: skip
ALT_FUNCTION_LINES = frozenset({2, 3, 4, 14, 15})
SCAN_LINES = tuple(line for line in GDO_CANDIDATE_LINES if line not in ALT_FUNCTION_LINES)
CE_PIN = {0: 24, 1: 26}
LIGHT_TEST_LEVELS = (2, 5)
OFF_ATTEMPTS = 3
OFF_CONFIRM_TIMEOUT_S = 30.0

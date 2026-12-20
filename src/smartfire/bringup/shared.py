# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared diagnostic exception conversion, wiring labels and operator instructions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from ..radio.errors import RadioError, diagnose_chip_errors
from .constants import HEADER_PIN
from .report import Level, StageResult

OPERATOR_PROMPT_LIGHT_FAN = (
    "Select LIGHT with the mode button: press up, wait for the beep, press down, wait. "
    "Then select FAN and do the same. Repeat once. Don't use FLAME."
)


def pin(line: int) -> str:
    """'GPIO24 (pin 18)'."""
    return f"GPIO{line} (pin {HEADER_PIN.get(line, '?')})"


@contextmanager
def radio_errors(result: StageResult) -> Iterator[None]:
    """Turn radio/transport exceptions into a diagnosed FAIL instead of a traceback."""
    try:
        with diagnose_chip_errors():
            yield
    except RadioError as exc:
        result.add(
            exc.check,
            Level.FAIL,
            str(exc),
            cause="the chip did not respond as expected" if exc.recent_status_bytes else "",
            next_step=exc.hint,
            evidence={"recent_status_bytes": exc.recent_status_bytes} if exc.recent_status_bytes else {},
        )

# SPDX-License-Identifier: GPL-3.0-or-later
"""Simulated GPIO inputs wired to the chip model."""

from dataclasses import dataclass, field

from .cc1101 import SimulatedCC1101

PULL_UP_LAST_LINE = 8
GDO2_PIN = 2


@dataclass
class SimGpio:
    """GPIO inputs wired to a SimulatedCC1101's GDO pins. ``wiring`` maps BCM line -> GDO pin."""

    chip: SimulatedCC1101
    wiring: dict[int, int] = field(default_factory=lambda: {24: 0, 25: 2})

    def _effective_wiring(self) -> dict[int, int]:
        wiring = dict(self.wiring)
        faults = self.chip.faults
        if "gdo_swapped" in faults:
            wiring = {line: (2 if gdo == 0 else 0) for line, gdo in wiring.items()}
        if "gdo0_open" in faults:
            wiring = {line: gdo for line, gdo in wiring.items() if gdo != 0}
        if "gdo2_open" in faults:
            wiring = {line: gdo for line, gdo in wiring.items() if gdo != GDO2_PIN}
        return wiring

    def read(self, line: int) -> int:
        """Level on a BCM line; floating inputs read their default pull (GPIO0-8 up, 9-27 down)."""
        gdo = self._effective_wiring().get(line)
        level = self.chip.gdo_level(gdo) if gdo is not None else None
        if level is None:
            return 1 if line <= PULL_UP_LAST_LINE else 0
        return level

    def close(self) -> None:
        """GpioInputs protocol; nothing to release."""

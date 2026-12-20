# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 2 · gdo: self-contained operator diagnostic stage."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ...bus.gpio import GpioInputs
from ...cc1101.driver import CC1101
from ...cc1101.registers import (
    Gdo,
    GdoSetting,
)
from ..constants import HEADER_PIN, SCAN_LINES
from ..report import Level, StageResult
from ..rig import Rig
from ..shared import pin, radio_errors


def _follows(radio: CC1101, read: Callable[[int], int], pin_no: int, line: int, cycles: int) -> bool:
    for _ in range(cycles):
        for level, cfg in ((0, Gdo.HW_LOW), (1, GdoSetting(Gdo.HW_LOW, invert=True).encode())):
            radio.set_gdo(pin_no, cfg)
            if read(line) != level:
                return False
    return True


def stage_gdo(rig: Rig) -> StageResult:
    """GDO wiring: force each GDO low/high and watch the Pi's GPIO; scan for mis-pinned wires."""
    result = StageResult(
        "gdo",
        "GDO wiring",
        confirmation="GDO0 and GDO2 reach the configured GPIO lines",
        required=frozenset({"gdo0", "gdo2"}),
    )
    lines = {0: rig.cfg.wiring.gdo0_line, 2: rig.cfg.wiring.gdo2_line}
    with radio_errors(result):
        gpio = rig.open_gpio(sorted(set(SCAN_LINES) | set(lines.values())))
        can_scan = gpio is not None
        if gpio is None:
            gpio = rig.open_gpio(list(lines.values()))
        if gpio is None:
            result.add(
                "gpio",
                Level.FAIL,
                f"GPIO unavailable: {rig.gpio_error}",
                next_step="see the platform stage (python3-libgpiod, gpio group)",
            )
            return result
        radio = rig.radio()
        radio.reset()
        try:
            for pin_no in lines:
                _check_gdo(
                    radio,
                    gpio,
                    result,
                    pin_no,
                    lines,
                    probe=GdoProbe(
                        rig.cfg.thresholds.gdo_follow_cycles, rig.cfg.thresholds.gdo_scan_cycles, can_scan=can_scan
                    ),
                )
        finally:
            for pin_no in lines:
                radio.set_gdo(pin_no, Gdo.HIGH_IMPEDANCE)
    return result


@dataclass(frozen=True)
class GdoProbe:
    """Cycle counts and availability of the header scan."""

    cycles: int
    scan_cycles: int
    can_scan: bool = field(kw_only=True)


def _check_gdo(
    radio: CC1101,
    gpio: GpioInputs,
    result: StageResult,
    pin_no: int,
    lines: dict[int, int],
    *,
    probe: GdoProbe,
) -> None:
    cycles, scan_cycles, can_scan = probe.cycles, probe.scan_cycles, probe.can_scan
    line = lines[pin_no]
    other = 2 if pin_no == 0 else 0
    radio.set_gdo(other, Gdo.HW_LOW)  # hold the other GDO still
    if _follows(radio, gpio.read, pin_no, line, cycles):
        result.add(
            f"gdo{pin_no}",
            Level.PASS,
            f"GDO{pin_no} -> {pin(line)} follows forced levels ({2 * cycles}/{2 * cycles})",
        )
        return
    hits = [ln for ln in SCAN_LINES if can_scan and _follows(radio, gpio.read, pin_no, ln, cycles=scan_cycles)]
    if hits:
        swapped = " (on the other GDO's line: GDO0/GDO2 swapped)" if lines[other] in hits else ""
        result.add(
            f"gdo{pin_no}",
            Level.FAIL,
            f"GDO{pin_no} found on {', '.join(map(pin, hits))}, not {pin(line)}{swapped}",
            cause="mis-pinned wire",
            next_step=f"move it to pin {HEADER_PIN[line]}, or rerun with --gdo{pin_no} {hits[0]}",
        )
        return
    level = gpio.read(line)
    result.add(
        f"gdo{pin_no}",
        Level.FAIL,
        f"GDO{pin_no}: {pin(line)} never follows; reads {level} constantly",
        cause="wire open (input sits at its default pull) or shorted to a rail",
        next_step=f"continuity GDO{pin_no} -> pin {HEADER_PIN[line]}",
    )

# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 3 · configure: self-contained operator diagnostic stage."""

from __future__ import annotations

from ...cc1101.driver import CC1101, Calibration
from ...cc1101.registers import (
    Gdo,
    MarcState,
    Strobe,
)
from ...radio.tuning import rx_profile, tx_profile
from ..report import Level, StageResult
from ..rig import Rig
from ..shared import radio_errors


def stage_configure(rig: Rig) -> StageResult:
    """Profiles write and read back; the synthesizer calibrates and locks. Receive only."""
    settings = rig.cfg.radio
    result = StageResult(
        "configure",
        "Configuration and synthesizer",
        confirmation="profiles write and read back exactly, and the synthesizer locks in the fireplace band",
        required=frozenset({"tx_config", "rx_config", "calibrate", "rx_entry"}),
    )
    with radio_errors(result):
        radio = rig.radio()
        radio.reset()
        for name, (regs, patable) in (("tx", tx_profile(settings)), ("rx", rx_profile(settings))):
            mismatches = radio.configure(regs, patable)
            if mismatches:
                result.add(
                    f"{name}_config",
                    Level.FAIL,
                    f"{name.upper()} profile readback differs: " + "; ".join(map(str, mismatches[:6])),
                    cause="SPI write integrity (rerun the spi stage at a lower clock) or a profile bug",
                    next_step="rerun `smartfire diag spi --hz 50000`",
                )
                return result
            result.add(
                f"{name}_config",
                Level.PASS,
                f"{name.upper()} profile: {len(regs)} registers + PATABLE read back identically",
            )
        cal = radio.calibrate()
        if not _report_calibration(result, settings.frequency_hz, cal):
            return result
        _check_rx_lock(rig, radio, result)
    return result


def _check_rx_lock(rig: Rig, radio: CC1101, result: StageResult) -> None:
    gpio = rig.open_gpio([rig.cfg.wiring.gdo0_line])
    if gpio is not None:
        radio.set_gdo(0, Gdo.PLL_LOCK)
    try:
        radio.strobe(Strobe.SRX)
        radio.wait_marcstate({MarcState.RX}, rig.cfg.timing.state_timeout_s)
        result.add("rx_entry", Level.PASS, "radio entered RX (receive only; nothing transmitted)")
        if gpio is None:
            result.add("pll_lock", Level.SKIP, "PLL lock pin check skipped (no GPIO)")
            return
        highs = sum(gpio.read(rig.cfg.wiring.gdo0_line) for _ in range(rig.cfg.thresholds.pll_lock_reads))
        if highs == rig.cfg.thresholds.pll_lock_reads:
            result.add(
                "pll_lock",
                Level.PASS,
                f"PLL lock indicator high on GDO0 ({highs}/{rig.cfg.thresholds.pll_lock_reads} reads)",
            )
        else:
            result.add(
                "pll_lock",
                Level.FAIL,
                f"PLL lock indicator high in only {highs}/{rig.cfg.thresholds.pll_lock_reads} reads",
                cause="synthesizer not locking at this frequency",
                next_step="check the crystal marking and --freq",
            )
    finally:
        radio.idle()
        radio.set_gdo(0, Gdo.HIGH_IMPEDANCE)


def _report_calibration(result: StageResult, frequency_hz: int, cal: Calibration) -> bool:
    if not cal.ok:
        result.add(
            "calibrate",
            Level.FAIL,
            f"synthesizer calibration failed (FSCAL1=0x{cal.fscal1:02X})",
            cause="frequency word outside the synthesizer range for this crystal (non-26 MHz crystal?) or a fault",
            next_step="read the crystal marking; check --freq",
        )
        return False
    result.add(
        "calibrate",
        Level.PASS,
        f"calibrated at {frequency_hz / 1e6:.3f} MHz "
        f"(FSCAL3..1 = 0x{cal.fscal3:02X} 0x{cal.fscal2:02X} 0x{cal.fscal1:02X})",
    )
    return True

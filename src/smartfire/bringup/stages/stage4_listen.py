# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 4 · listen: self-contained operator diagnostic stage."""

from __future__ import annotations

import statistics

from ...config import Thresholds
from ...radio.proflame_radio import ProflameRadio, decode_capture, peak_rssi
from ..report import Level, StageResult
from ..rig import Rig
from ..shared import OPERATOR_PROMPT_LIGHT_FAN, radio_errors


def stage_listen(
    rig: Rig, *, seconds: float | None = None, sweep: bool = False, dwell_s: float | None = None
) -> StageResult:
    """Hear the remote: RSSI rise over the noise floor plus decoded Proflame frames. Receive only."""
    settings = rig.cfg.radio
    seconds = rig.cfg.timing.listen_s if seconds is None else seconds
    dwell_s = rig.cfg.timing.sweep_dwell_s if dwell_s is None else dwell_s
    result = StageResult(
        "listen",
        "Passive RF: hear the remote",
        confirmation="the remote's Proflame bursts are clearly received at the tuned frequency",
        required=frozenset({"rise"} | ({"sweep"} if sweep else set())),
    )
    with radio_errors(result):
        radio = rig.proflame()
        radio.start_session()
        base = radio.listen(rig.cfg.timing.noise_floor_s, settings=settings)
        floor = statistics.median(dbm for _, dbm in base.rssi) if base.rssi else rig.cfg.thresholds.noise_floor_dbm
        result.add("noise_floor", Level.INFO, f"noise floor {floor:.1f} dBm at {settings.frequency_hz / 1e6:.3f} MHz")
        rig.prompt(
            "press_buttons",
            f"\nListen for {seconds:.0f} s from about 1 m away. Press, wait for the beep, press again (~every 5 s).\n"
            f"{OPERATOR_PROMPT_LIGHT_FAN}\nPress Enter to start... ",
        )
        report = radio.listen(seconds, settings=settings)
        bursts, _ = decode_capture(report, settings.rx_oversample)
        _judge_rise(result, floor, peak_rssi(report, floor), len(bursts), rig.cfg.thresholds)
        if sweep:
            _sweep(rig, radio, dwell_s, floor, result)
        radio.stop()
    return result


def _judge_rise(result: StageResult, floor: float, peak: float, bursts: int, thresholds: Thresholds) -> None:
    rise = peak - floor
    evidence = {"floor_dbm": floor, "peak_dbm": peak, "rise_db": rise, "bursts_decoded": bursts}
    if bursts >= thresholds.listen_min_bursts:
        result.add(
            "rise",
            Level.PASS,
            f"{bursts} Proflame bursts decoded; peak {peak:.1f} dBm, {rise:.1f} dB above the floor",
            evidence=evidence,
        )
        if rise < thresholds.rise_pass_db:
            result.add(
                "margin",
                Level.WARN,
                f"weak signal ({rise:.1f} dB rise)",
                cause="off-band module matching or antenna",
                next_step="move closer; reorient the antenna",
            )
    elif bursts:
        result.add(
            "rise",
            Level.WARN,
            f"few bursts decoded ({bursts}; need {thresholds.listen_min_bursts}), peak {peak:.1f} dBm",
            next_step=(
                "move closer; check press timing and wait for each beep; run the learn stage for decode statistics"
            ),
            evidence=evidence,
        )
    elif rise >= thresholds.rise_weak_db:
        result.add(
            "rise",
            Level.FAIL,
            f"energy received ({rise:.1f} dB rise) but no Proflame frames",
            cause="another 315 MHz device (key fob, tire sensor), or the remote's carrier is off-tune",
            next_step="run with --sweep; then the learn stage shows decode statistics",
            evidence=evidence,
        )
    else:
        result.add(
            "rise",
            Level.FAIL,
            f"no clear signal: peak {peak:.1f} dBm vs floor {floor:.1f} dBm",
            cause="antenna missing; wrong frequency (crystal not 26 MHz?); remote battery; RX config",
            next_step="check antenna and crystal marking; run with --sweep",
            evidence=evidence,
        )


def _sweep(rig: Rig, radio: ProflameRadio, dwell_s: float, floor: float, result: StageResult) -> None:
    limits = rig.cfg.thresholds
    steps = limits.sweep_frequencies(rig.cfg.radio.frequency_hz)
    if not steps:
        result.add("sweep", Level.FAIL, "no in-band sweep steps", next_step="check the configured sweep endpoints")
        return
    rig.prompt(
        "press_buttons",
        f"\nSweep: {len(steps)} frequencies, up to {dwell_s:g} s waiting for a transmission at each.\n"
        "Keep making LIGHT and FAN changes through the sweep. Wait for each beep before pressing again.\n"
        "Press Enter to start... ",
    )
    table: list[tuple[int, float, int]] = []
    for frequency in steps:
        settings = radio.at_frequency(frequency, limits.sweep_bandwidth_hz)
        report = radio.listen_for_transmission(dwell_s, settings=settings, floor_dbm=floor)
        bursts, _ = decode_capture(report, settings.rx_oversample)
        peak = peak_rssi(report, limits.missing_peak_dbm)
        table.append((frequency, peak, len(bursts)))
        result.add(
            "sweep_step", Level.INFO, f"{frequency / 1e6:.3f} MHz: peak {peak:.1f} dBm, {len(bursts)} decoded bursts"
        )
    _report_sweep(result, table, limits.sweep_bandwidth_hz)


def _report_sweep(result: StageResult, table: list[tuple[int, float, int]], bandwidth_hz: int) -> None:
    best_f, best_dbm, best_bursts = max(table, key=lambda observation: (observation[2] > 0, observation[1]))
    edge = best_f in (table[0][0], table[-1][0])
    if not best_bursts:
        next_step = "check press timing and repeat the sweep"
    elif edge:
        next_step = f"recenter the sweep on --freq {best_f} and repeat it"
    else:
        next_step = f"use --freq {best_f} from the learn stage onward (RX and TX share one crystal)"
    result.add(
        "sweep",
        Level.WARN if edge or not best_bursts else Level.PASS,
        f"strongest at {best_f / 1e6:.3f} MHz ({best_dbm:.1f} dBm, {best_bursts} bursts) with a "
        f"{bandwidth_hz // 1000} kHz filter" + (" (at the sweep edge)" if edge else ""),
        next_step=next_step,
        evidence={
            "table": {f"{frequency / 1e6:.3f}": [round(dbm, 1), burst_count] for frequency, dbm, burst_count in table},
            "best_hz": best_f,
        },
    )

# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 5 · learn: self-contained operator diagnostic stage."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path

from ...config import Thresholds
from ...proflame2.codec import Frame
from ...proflame2.decoder import ScanStats
from ...proflame2.layout import CHIP_RATE_BPS, DEFAULT_COPIES
from ...proflame2.learning import LearnResult, learn_profile
from ...proflame2.remote import RemoteProfile
from ...proflame2.state import FireplaceState
from ...radio.proflame_radio import (
    BurstTiming,
    SampleFrame,
    decode_sample_bursts,
    measure_burst_timing,
    peak_rssi,
    rssi_transmissions,
    tx_burst_timing,
)
from ...store import DEFAULT_PROFILE_PATH, LearnedRecord, load_record, save_record
from ..report import Level, StageResult
from ..rig import Rig
from ..shared import radio_errors

MAX_SPACING_SPREAD_CHIPS = 1
MAX_GAP_DRIFT_CHIPS = 2
LEARN_PROMPT = (
    "With the fire ON: select LIGHT, press up, wait for the beep, press down, wait; select FAN and do the same; "
    "repeat once; finish with OFF as the last press "
    "(the saved baseline is the last frame, and the replay stage needs OFF)."
)


def stage_learn(rig: Rig, *, seconds: float | None = None, profile_path: Path = DEFAULT_PROFILE_PATH) -> StageResult:
    """Learn the remote's profile, verify the encoder reproduces every capture, and save it. Receive only."""
    settings = rig.cfg.radio
    seconds = rig.cfg.timing.learn_s if seconds is None else seconds
    result = StageResult(
        "learn",
        "Learn and decode the remote",
        confirmation="remote profile learned, and our encoder reproduces every captured frame bit for bit",
        required=frozenset({"learn", "encoder", "saved"}),
    )
    with radio_errors(result):
        radio = rig.proflame()
        radio.prepare_receive()
        rig.prompt("press_buttons", f"\nListen for {seconds:.0f} s. {LEARN_PROMPT}\nPress Enter to start... ")
        report = radio.capture(seconds)
        bursts, stats = decode_sample_bursts(report, settings.rx_oversample)
        peak = peak_rssi(report, rig.cfg.thresholds.missing_peak_dbm)
        transmissions = rssi_transmissions(report, rig.cfg.thresholds.rise_pass_db, rig.cfg.timing.rssi_event_gap_s)
        result.add(
            "capture",
            Level.INFO,
            f"captured {len(report.data)} bytes ({report.overflows} overflows), peak {peak:.1f} dBm; "
            f"{len(transmissions)} transmissions seen, {len(bursts)} decoded; {stats.summary()}",
            evidence={"transmissions_seen": len(transmissions), "bursts_decoded": len(bursts)},
        )
        _report_overflows(result, report.overflows)
        if not bursts:
            _explain_no_frames(result, len(transmissions), peak, stats, rig.cfg.thresholds)
            return result
        _report_burst_consistency(result, bursts)
        frames = [decoded.frame for burst in bursts for decoded in burst]
        profile = _report_learning(result, learn_profile(frames, rig.cfg.thresholds))
        if profile is None:
            return result
        remote_bursts = [[decoded for decoded in burst if decoded.frame.serial == profile.serial] for burst in bursts]
        timing = measure_burst_timing(
            [burst for burst in remote_bursts if burst], settings.rx_oversample, report, transmissions
        )
        _report_timing(result, timing)
        _save_learned(
            result,
            frames,
            profile,
            frequency_hz=settings.frequency_hz,
            timing=timing,
            profile_path=profile_path,
        )
    return result


def _explain_no_frames(
    result: StageResult, transmissions: int, peak: float, stats: ScanStats, thresholds: Thresholds
) -> None:
    if not transmissions:
        result.add("learn", Level.FAIL, "no transmissions seen: press the remote during the listening window")
        return
    if peak < thresholds.no_signal_dbm:
        cause, next_step = "transmissions seen but no frames decoded; signal is weak", "go back to the listen stage"
    elif stats.sync_candidates == 0:
        cause = "energy received but no frame structure: data rate or demodulator threshold"
        next_step = "try --oversample 8 or 1; check --freq against the listen sweep"
    else:
        cause = f"frames start but fail: {dict(stats.failures.most_common(3))}"
        next_step = "check --freq (listen sweep) and --oversample; move closer to reduce noise"
    result.add("learn", Level.FAIL, "no valid frames decoded", cause=cause, next_step=next_step)


def _report_burst_consistency(result: StageResult, bursts: list[list[SampleFrame]]) -> None:
    inconsistent = sum(1 for burst in bursts if len({decoded.frame for decoded in burst}) > 1)
    if inconsistent:
        result.add(
            "burst_consistency",
            Level.WARN,
            f"{inconsistent} bursts contain differing copies",
            cause="bit errors at the margin of reception",
            next_step="move closer; the learning gates still apply",
        )


def _report_timing(result: StageResult, timing: BurstTiming) -> None:
    tx = tx_burst_timing(timing.inferred_copies, timing.gap_chips)
    spacing_ms = None
    measurement = "copy spacing and gap unavailable"
    if timing.spacing_chips is not None and timing.spread_chips is not None:
        spacing_ms = 1000 * timing.spacing_chips / CHIP_RATE_BPS
        measurement = (
            f"copy spacing {timing.spacing_chips:.2f} chips ({spacing_ms:.2f} ms), "
            f"spread {timing.spread_chips:.2f} chips, measured gap {timing.gap_chips} chips"
        )
    result.add(
        "timing",
        Level.INFO,
        f"copies/burst observed {sorted(set(timing.observed_copies))}, inferred {timing.inferred_copies}; "
        f"{measurement}; TX will use {tx.copies} copies with {tx.gap_chips}-chip gaps",
        evidence={
            "observed_copies": timing.observed_copies,
            "inferred_copies": timing.inferred_copies,
            "rssi_copies": timing.rssi_copies,
            "rssi_estimate_rejected": timing.rssi_estimate_rejected,
            "spacing_chips": timing.spacing_chips,
            "spacing_ms": spacing_ms,
            "spread_chips": timing.spread_chips,
            "gap_chips": timing.gap_chips,
            "tx_copies": tx.copies,
            "tx_gap_chips": tx.gap_chips,
        },
    )
    if timing.rssi_estimate_rejected:
        result.add(
            "copy_inference",
            Level.WARN,
            f"RSSI estimate of {timing.rssi_copies} copies exceeds the observed maximum "
            f"of {max(timing.observed_copies)} by more than one. Using {timing.inferred_copies} copies",
        )
    elif timing.rssi_copies is None:
        result.add(
            "copy_inference",
            Level.WARN,
            f"no usable RSSI duration for copy count; using {DEFAULT_COPIES} or more if observed",
        )
    if tx.note:
        result.add("tx_timing_defaults", Level.WARN, f"TX will use default burst timing: {tx.note}")
    if timing.spread_chips is not None and timing.spread_chips > MAX_SPACING_SPREAD_CHIPS:
        result.add(
            "spacing_spread",
            Level.WARN,
            f"copy spacing spread of {timing.spread_chips:.2f} chips exceeds {MAX_SPACING_SPREAD_CHIPS} chip",
            next_step="repeat the learn stage and compare timing",
        )


def _report_coverage(result: StageResult, states: list[FireplaceState]) -> None:
    varied: list[str] = []
    fixed: dict[str, str | int] = {}
    for field in fields(FireplaceState):
        name = "pilot" if field.name == "cpi" else field.name
        values = {getattr(state, field.name) for state in states}
        if len(values) > 1:
            varied.append(name)
            continue
        value = values.pop()
        if name == "pilot":
            fixed[name] = "CPI" if value else "IPI"
        elif name == "power":
            fixed[name] = "ON" if value else "OFF"
        elif isinstance(value, bool):
            fixed[name] = "on" if value else "off"
        else:
            fixed[name] = value
    result.add(
        "coverage",
        Level.INFO,
        f"state coverage: varied: {', '.join(varied) or 'none'}; "
        f"fixed: {', '.join(f'{name}={value}' for name, value in fixed.items()) or 'none'}",
        evidence={"varied": varied, "fixed": fixed},
    )


def _check_encoder(result: StageResult, frames: list[Frame], profile: RemoteProfile) -> bool:
    unique = list(dict.fromkeys(frame for frame in frames if frame.serial == profile.serial))
    states: list[FireplaceState] = []
    mismatched, undecodable, thermostat = 0, 0, 0
    for frame in unique:
        try:
            state = frame.state()
        except ValueError:
            undecodable += 1
            continue
        states.append(state)
        thermostat += state.thermostat
        mismatched += Frame.encode(state, profile) != frame
    if mismatched:
        result.add(
            "encoder",
            Level.FAIL,
            f"encoder differs from {mismatched} of {len(unique)} captured frames",
            cause="encoder field mapping or protocol variant",
            next_step="compare bit diffs (frame.hex) word by word",
        )
        return False
    result.add(
        "encoder",
        Level.PASS,
        f"encoder reproduces all {len(unique) - undecodable} decodable captured frames bit for bit",
    )
    if states:
        _report_coverage(result, states)
    if undecodable:
        result.add(
            "semantics",
            Level.WARN,
            f"{undecodable} frames carry values outside the known fields (level 7 / reserved bits)",
        )
    if thermostat:
        result.add(
            "thermostat", Level.WARN, "thermostat/SMART frames seen: v1 never transmits while that's the latest state"
        )
    return True


def _last_observed_state(frames: list[Frame], profile: RemoteProfile) -> FireplaceState | None:
    for frame in reversed(frames):
        if frame.serial == profile.serial:
            try:
                return frame.state()
            except ValueError:
                continue
    return None


def _report_overflows(result: StageResult, overflows: int) -> None:
    if overflows:
        result.add(
            "overflow",
            Level.WARN,
            f"{overflows} RX FIFO overflows (segments decoded separately)",
            cause="host polling too slow",
            next_step="reduce system load; lower --oversample",
        )


def _report_other_remotes(result: StageResult, count: int) -> None:
    if count:
        result.add(
            "other_remotes",
            Level.WARN,
            f"other Proflame remotes heard ({count} frames)",
            cause="a neighbour's or a second remote",
            next_step="learning uses the most frequent remote; confirm it's yours",
        )


def _save_learned(
    result: StageResult,
    frames: list[Frame],
    profile: RemoteProfile,
    *,
    frequency_hz: int,
    timing: BurstTiming,
    profile_path: Path,
) -> None:
    if not _check_encoder(result, frames, profile):
        return
    last_state = _last_observed_state(frames, profile)
    if last_state is None:
        result.add(
            "saved",
            Level.FAIL,
            "no decodable state to record as the current fireplace state",
            next_step="repeat the learn stage",
        )
        return
    _report_gap_drift(result, profile_path, timing.gap_chips)
    try:
        record = LearnedRecord(profile, last_state, "observed", frequency_hz, timing.inferred_copies, timing.gap_chips)
        path = save_record(record, profile_path)
    except OSError as exc:
        result.add(
            "saved",
            Level.FAIL,
            f"could not save the learned profile: {exc}",
            next_step="check storage and rerun the learn stage",
        )
        return
    result.add(
        "saved",
        Level.PASS,
        f"profile and last observed state saved to {path} (mode 0600)",
        evidence={"last_state": last_state.describe()},
    )


def _report_gap_drift(result: StageResult, profile_path: Path, gap_chips: int | None) -> None:
    if gap_chips is None:
        return
    try:
        previous_gap = load_record(profile_path).gap_chips
    except (OSError, ValueError, TypeError, KeyError):
        return
    if previous_gap is not None and abs(previous_gap - gap_chips) > MAX_GAP_DRIFT_CHIPS:
        result.add(
            "gap_drift",
            Level.WARN,
            f"measured gap changed from {previous_gap} to {gap_chips} chips (more than {MAX_GAP_DRIFT_CHIPS} chips)",
            next_step="repeat the learn stage with the same remote and compare timing",
            evidence={"previous_gap_chips": previous_gap, "gap_chips": gap_chips},
        )


def _report_learning(result: StageResult, learned: LearnResult) -> RemoteProfile | None:
    _report_other_remotes(result, sum(learned.other_serials.values()))
    if learned.profile is None or not learned.ok:
        result.add(
            "learn",
            Level.FAIL,
            "profile not learned: " + "; ".join(learned.problems),
            next_step="repeat the learn stage",
        )
        return None
    profile = learned.profile
    result.add(
        "learn",
        Level.PASS,
        f"profile learned from {learned.frames_used} frames ({learned.distinct_cmd1} distinct cmd1, "
        f"{learned.distinct_cmd2} distinct cmd2): {profile.redacted()}",
    )
    return profile

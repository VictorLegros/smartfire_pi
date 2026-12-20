# SPDX-License-Identifier: GPL-3.0-or-later
"""Transmit gating, diagnosed outcomes and private state persistence for operator tests."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..proflame2.policy import CommandRejectedError
from ..proflame2.state import Features, FireplaceState
from ..radio.errors import RadioError
from ..radio.proflame_radio import ProfileReadbackError, tx_burst_timing
from ..store import LearnedRecord, load_record, save_record
from .report import Level, StageResult
from .rig import Rig

REPLAY_FEATURES = Features(light=True, fan=True, front=True, aux=True, cpi=True)


@dataclass
class SendOutcome:
    """Result of one transmission attempt, independent of the persisted state."""

    ok: bool
    message: str
    cause: str = ""
    next_step: str = ""
    timing_warning: str = ""
    states: tuple[str, ...] = ()


def send(
    rig: Rig,
    record: LearnedRecord,
    state: FireplaceState,
    *,
    before_key: Callable[[float], None] | None = None,
    before_strobe: Callable[[], None] | None = None,
    features: Features = REPLAY_FEATURES,
    allow_on_with_flame_zero: bool = True,
) -> SendOutcome:
    """Attempt one validated command and diagnose expected radio or policy failures."""
    try:
        radio = rig.proflame(
            profile=record.profile, features=features, copies=record.copies, gap_chips=record.gap_chips
        )
        report = radio.send(
            state,
            allow_on_with_flame_zero=allow_on_with_flame_zero,
            before_key=before_key,
            before_strobe=before_strobe,
        )
    except ProfileReadbackError:
        return SendOutcome(
            ok=False,
            message="TX profile readback differs; not transmitting",
            next_step="rerun the ladder (spi, gdo, configure)",
        )
    except CommandRejectedError as exc:
        return SendOutcome(ok=False, message=f"refused: {exc}")
    except (RadioError, ValueError) as exc:
        return SendOutcome(
            ok=False,
            message=f"transmission failed: {exc}",
            cause="calibration failure, FIFO refill too slow, radio not reaching TX, or SPI fault",
            next_step=getattr(exc, "hint", "") or "rerun the ladder (spi, gdo, configure); reduce system load",
        )
    if not report.stopped_cleanly:
        return SendOutcome(
            ok=False,
            message="radio IDLE could not be confirmed after sending",
            next_step="rerun the ladder (spi, gdo, configure)",
        )
    message = (
        f"sent {state.describe()}: {report.payload_bytes} bytes in {report.duration_s:.3f} s (expected "
        f"{report.expected_duration_s:.3f} s), states {' -> '.join(report.states)}, min FIFO {report.min_fifo_level}"
    )
    deviation = abs(report.duration_s - report.expected_duration_s) / report.expected_duration_s
    warning = f"burst duration off by {deviation:.0%}" if deviation > rig.cfg.thresholds.tx_duration_tolerance else ""
    return SendOutcome(report.reached_tx, message, timing_warning=warning, states=tuple(report.states))


def record_send(result: StageResult, name: str, outcome: SendOutcome, *, fail_level: Level = Level.FAIL) -> None:
    """Record a transmission outcome and any burst timing warning."""
    result.add(
        name,
        Level.PASS if outcome.ok else fail_level,
        outcome.message,
        cause=outcome.cause,
        next_step=outcome.next_step,
    )
    if outcome.timing_warning:
        result.add(
            f"{name}_timing", Level.WARN, outcome.timing_warning, next_step="compare with the learn-stage timing"
        )


def save_state(record: LearnedRecord, path: Path, result: StageResult, *, fail_level: Level = Level.WARN) -> bool:
    """Persist a state and report whether it is durable."""
    try:
        save_record(record, path)
    except OSError as exc:
        result.add("save", fail_level, f"could not save the last known state: {exc}")
        return False
    return True


def load_transmit_record(
    rig: Rig, result: StageResult, *, transmit: bool, profile_path: Path, use_saved_state: bool = True
) -> LearnedRecord | None:
    """Require operator transmit mode and load a usable private profile."""
    if not transmit:
        result.add("gate", Level.FAIL, "transmit stages need --transmit (operator-run)")
        return None
    if not rig.interactive_input:
        result.add(
            "gate",
            Level.FAIL,
            "transmit stages need an interactive terminal (stdin must be a TTY)",
            next_step="rerun from a terminal and answer the prompts in person",
        )
        return None
    try:
        record = load_record(profile_path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        result.add(
            "profile",
            Level.FAIL,
            f"no usable learned profile at {profile_path}: {exc}",
            next_step="run the learn stage first",
        )
        return None
    age = time.time() - record.updated_at
    if use_saved_state and age > rig.cfg.safety.stale_record_s:
        result.add(
            "stale",
            Level.WARN,
            f"last known state is {age / 3600:.1f} h old",
            next_step="if the remote was used since, re-run the learn stage",
        )
    if record.frequency_hz is not None and record.frequency_hz != rig.cfg.radio.frequency_hz:
        result.add(
            "frequency",
            Level.WARN,
            f"transmitting at {rig.cfg.radio.frequency_hz} Hz. The learn stage recorded {record.frequency_hz} Hz",
        )
    return record


def report_burst_timing(result: StageResult, record: LearnedRecord) -> str:
    """Log the effective burst timing and return the same text for operator confirmation."""
    timing = tx_burst_timing(record.copies, record.gap_chips)
    message = f"TX burst timing: {timing.copies} copies, {timing.gap_chips}-chip gaps"
    if timing.note:
        message += f" (defaults: {timing.note})"
    elif record.copies != timing.copies:
        message += f" (learned {record.copies} copies)"
    result.add(
        "burst_timing",
        Level.WARN if timing.note else Level.INFO,
        message,
        next_step="re-run the learn stage to measure the remote's timing" if timing.note else "",
        evidence={
            "learned_copies": record.copies,
            "learned_gap_chips": record.gap_chips,
            "tx_copies": timing.copies,
            "tx_gap_chips": timing.gap_chips,
        },
    )
    return message


def require_fire_off(result: StageResult, state: FireplaceState) -> bool:
    """Accept a recorded OFF baseline for a bring-up transmission."""
    if state.power:
        result.add(
            "baseline",
            Level.FAIL,
            "last known state has the fire ON; this step must start with the fire OFF",
            next_step="turn the fire off with the OEM remote, then re-run the learn stage so the baseline is current",
        )
        return False
    return True

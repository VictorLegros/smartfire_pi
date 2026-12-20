# SPDX-License-Identifier: GPL-3.0-or-later
"""Check the local transmit path by replaying the saved OFF state."""

from __future__ import annotations

from pathlib import Path

from ...store import DEFAULT_PROFILE_PATH
from ..command import load_transmit_record, record_send, report_burst_timing, require_fire_off, send
from ..report import Level, StageResult
from ..rig import Rig


def stage_replay(rig: Rig, *, transmit: bool = False, profile_path: Path = DEFAULT_PROFILE_PATH) -> StageResult:
    """Replay the saved OFF state and verify the radio's state trace and burst duration."""
    settings = rig.cfg.radio
    result = StageResult(
        "replay",
        "Transmit path: no-change replay",
        confirmation=(
            "transmit path verified. Reception is not tested here; confirm it with the command-stage adjustments."
        ),
        required=frozenset({"tx", "tx_path"}),
    )
    record = load_transmit_record(rig, result, transmit=transmit, profile_path=profile_path)
    if record is None:
        return result
    timing = report_burst_timing(result, record)
    if not require_fire_off(result, record.last_state):
        return result
    state = record.last_state
    answer = rig.prompt(
        "confirm_tx",
        f"\nAbout to transmit the fireplace's CURRENT state unchanged:\n  {state.describe()}\n"
        f"at {settings.tx_power_dbm} dBm, {settings.frequency_hz / 1e6:.3f} MHz. The receiver may be silent.\n"
        f"Only if no remote button was pressed since the learn stage.\n{timing}\nType YES to transmit: ",
    )
    if answer != "YES":
        result.add("confirm", Level.SKIP, "not confirmed; nothing transmitted")
        return result
    outcome = send(rig, record, state)
    record_send(result, "tx", outcome)
    if outcome.ok:
        states = iter(outcome.states)
        if "TX" not in states or "IDLE" not in states:
            result.add(
                "tx_path", Level.FAIL, "TX -> IDLE not observed", next_step="rerun the ladder (spi, gdo, configure)"
            )
        elif outcome.timing_warning:
            result.add("tx_path", Level.FAIL, "burst airtime outside tolerance")
        else:
            result.add("tx_path", Level.PASS, "observed TX -> IDLE and burst airtime within tolerance")
    return result

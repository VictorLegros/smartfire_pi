# SPDX-License-Identifier: GPL-3.0-or-later
"""Single operator-confirmed light, flame, adjustment, or shutdown command."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ...store import DEFAULT_PROFILE_PATH, LearnedRecord
from ..command import load_transmit_record, report_burst_timing, require_fire_off
from ..constants import LIGHT_TEST_LEVELS
from ..flame_test import FlameTest
from ..report import Level, StageResult
from ..rig import Rig
from ..signals import OperatorAbortError, collect_operator_signals
from .stage7_adjustment import ADJUSTMENTS, stage_adjustment

COMMAND_STEPS = ("light", "flame", "off", *ADJUSTMENTS)
REMOTE_SHUTDOWN_NOTE = (
    "Remove the OEM remote's batteries (or press OFF on it) afterwards: its delayed re-send can re-light the fire."
)


def stage_command(
    rig: Rig,
    *,
    transmit: bool = False,
    step: str = "light",
    on_seconds: float | None = None,
    profile_path: Path = DEFAULT_PROFILE_PATH,
) -> StageResult:
    """Run an OFF-baseline test, a fresh burning-baseline adjustment, or a shutdown."""
    if step in ADJUSTMENTS:
        return stage_adjustment(rig, step=step, transmit=transmit, profile_path=profile_path)
    if step not in COMMAND_STEPS:
        raise ValueError(f"step must be one of {', '.join(COMMAND_STEPS)}")
    flame = step == "flame"
    shutdown = step == "off"
    result = StageResult(
        "command",
        f"Single command ({step})",
        confirmation=(
            "the operator confirmed the fire is OFF"
            if shutdown
            else "the fireplace acted on our command (beep + effect) and was restored"
        ),
        required=(
            frozenset({"restore", "off_confirmed"})
            if shutdown
            else frozenset({"tx", "effect", "restore"} | ({"off_confirmed"} if flame else set()))
        ),
    )
    record = load_transmit_record(
        rig, result, transmit=transmit, profile_path=profile_path, use_saved_state=not shutdown
    )
    if record is None:
        return result
    timing = report_burst_timing(result, record)
    if shutdown:
        _shutdown(rig, record, result, profile_path, timing)
        return result
    if not require_fire_off(result, record.last_state):
        return result
    before = record.last_state
    if flame:
        on_seconds = rig.cfg.safety.flame_duration(on_seconds)
        target, restore = replace(before, power=True, flame=1), before
        question = "Flame at level 1 lit? [y/n] (OFF follows your answer or the deadline): "
    else:
        light = max(LIGHT_TEST_LEVELS, key=lambda level: abs(level - before.light))
        target, restore = replace(before, light=light), before
        question = f"Light should change from {before.light} to {target.light}. Beep AND light changed? [y/n]: "
    answer = rig.prompt(
        "confirm_tx",
        f"\nOperator present? CO alarm present? Receiver switch on REMOTE?\nAbout to send: {target.describe()}\n"
        f"at {rig.cfg.radio.tx_power_dbm} dBm, {rig.cfg.radio.frequency_hz / 1e6:.3f} MHz.\n"
        f"{timing}\nType YES to transmit: ",
    )
    if answer != "YES":
        result.add("confirm", Level.SKIP, "not confirmed; nothing transmitted")
        return result
    FlameTest(
        rig=rig,
        record=record,
        target=target,
        restore=restore,
        result=result,
        profile_path=profile_path,
        question=question,
        on_seconds=on_seconds,
    ).run()
    return result


def _shutdown(rig: Rig, record: LearnedRecord, result: StageResult, profile_path: Path, timing: str) -> None:
    target = replace(record.last_state, power=False, thermostat=False)
    settings = rig.cfg.radio
    with collect_operator_signals() as signals:
        try:
            answer = rig.prompt(
                "confirm_tx",
                f"\nAbout to send OFF: {target.describe()}\n"
                f"at {settings.tx_power_dbm} dBm, {settings.frequency_hz / 1e6:.3f} MHz.\n"
                f"{timing}\n{REMOTE_SHUTDOWN_NOTE}\nType YES to transmit: ",
                checkpoint=signals.raise_if_received,
            )
        except (KeyboardInterrupt, OperatorAbortError) as exc:
            result.add("interrupted", Level.WARN, f"interrupted ({str(exc) or type(exc).__name__}); nothing sent")
            return
        if answer != "YES":
            result.add("confirm", Level.SKIP, "not confirmed; nothing transmitted")
            return
        FlameTest.restore_off(rig, record, target, result, profile_path, retry_unanswered=True)
        if signals.first_signal is not None:
            result.add("interrupted", Level.WARN, f"{signals.first_signal} received during OFF restoration")
    if "off_confirmed" in result.missing:
        result.add("possible_on", Level.WARN, "OFF unconfirmed; possible ON")
    result.add("coexistence", Level.INFO, REMOTE_SHUTDOWN_NOTE)

# SPDX-License-Identifier: GPL-3.0-or-later
"""An operator-confirmed single-level adjustment on an already-burning fireplace."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, replace
from pathlib import Path

from ...proflame2.layout import LEVEL_MAX
from ...proflame2.policy import CommandRejectedError, validate_transmit
from ...proflame2.state import FireplaceState
from ...radio.proflame_radio import decode_sample_bursts
from ...store import LearnedRecord
from ..command import load_transmit_record, record_send, report_burst_timing, save_state, send
from ..flame_test import FlameTest
from ..report import Level, StageResult
from ..rig import Rig
from ..shared import radio_errors
from ..signals import OperatorAbortError, OperatorSignals, collect_operator_signals

ADJUSTMENTS = {
    "light-up": ("light", 1),
    "light-down": ("light", -1),
    "fan-up": ("fan", 1),
    "fan-down": ("fan", -1),
    "flame-down": ("flame", -1),
}
BASELINE_WAIT_S = 30.0
BASELINE_EXPIRED = "baseline too old; repeat"
MIN_FLAME_BEFORE_STEP_DOWN = 2  # The lowered flame must still be at least one.
# Use a slightly faster sample rate to bound age conservatively despite register rounding and oscillator tolerance.
RX_RATE_MARGIN = 1.01


def stage_adjustment(rig: Rig, *, step: str, transmit: bool, profile_path: Path) -> StageResult:
    """Apply the transmit gates before observing a fresh baseline for the requested step."""
    field, change = ADJUSTMENTS[step]
    result = StageResult(
        "command",
        f"Single adjustment ({step})",
        confirmation="the receiver beeped and the operator confirmed the one-level change",
        required=frozenset({"tx", "beep", "effect"}),
    )
    record = load_transmit_record(rig, result, transmit=transmit, profile_path=profile_path, use_saved_state=False)
    if record is not None:
        Adjustment(rig, record, result, profile_path, field, change).run()
    return result


@dataclass
class Adjustment:
    """One adjustment with cooperative abort checkpoints and an optional operator-requested OFF."""

    rig: Rig
    record: LearnedRecord
    result: StageResult
    profile_path: Path
    field: str
    change: int
    flame_if_sent: int | None = None

    def run(self) -> None:
        """Capture, confirm and send within one guarded operator session."""
        with collect_operator_signals() as signals:
            try:
                with radio_errors(self.result):
                    self._run(signals)
                signals.raise_if_received()
            except (KeyboardInterrupt, OperatorAbortError) as exc:
                note = "; nothing transmitted" if self.flame_if_sent is None else ""
                level = Level.WARN if self.flame_if_sent is None else Level.FAIL
                self.result.add("interrupted", level, f"interrupted ({str(exc) or type(exc).__name__}){note}")
                self._report_possible_on()

    def _run(self, signals: OperatorSignals) -> None:
        try:
            baseline, observed_at = self._listen(signals)
            target = self._target(baseline)
        except ValueError as exc:
            self.result.add("baseline", Level.FAIL, str(exc), next_step="check the OEM remote and repeat the step")
            return
        settings = self.rig.cfg.radio
        timing = report_burst_timing(self.result, self.record)
        deadline = observed_at + self.rig.cfg.safety.baseline_max_age_s
        answer = self.rig.prompt(
            "adjust_confirm",
            f"\nOperator present? CO alarm present? Receiver switch on REMOTE?\n"
            f"Observed baseline: {baseline.describe()}\nAbout to send: {target.describe()}\n"
            f"at {settings.tx_power_dbm} dBm, {settings.frequency_hz / 1e6:.3f} MHz.\n{timing}\n"
            "Confirm the fire is still burning and the OEM remote has stayed untouched since the LIGHT change.\n"
            "This command carries power ON. Type YES to transmit: ",
            checkpoint=signals.raise_if_received,
            deadline=deadline,
        )
        signals.raise_if_received()
        if self.rig.clock() >= deadline:
            self.result.add("baseline", Level.FAIL, BASELINE_EXPIRED)
            return
        if answer != "YES":
            self.result.add("confirm", Level.SKIP, "not confirmed; nothing transmitted")
            return

        def require_fresh_baseline() -> None:
            # Leave time for the chip's transition to TX after STX.
            if self.rig.clock() + self.rig.cfg.timing.state_timeout_s >= deadline:
                raise CommandRejectedError(BASELINE_EXPIRED)

        def before_key(_budget: float) -> None:
            signals.raise_if_received()
            require_fresh_baseline()

        def before_strobe() -> None:
            require_fresh_baseline()
            signals.raise_if_received()
            self.flame_if_sent = target.flame

        outcome = send(
            self.rig,
            self.record,
            target,
            before_key=before_key,
            before_strobe=before_strobe,
            features=self.rig.cfg.features,
            allow_on_with_flame_zero=False,
        )
        record_send(self.result, "tx", outcome)
        if not outcome.ok:
            signals.raise_if_received()
            self._report_possible_on()
            return
        self.record.last_state, self.record.last_state_source = target, "commanded"
        save_state(self.record, self.profile_path, self.result)
        signals.raise_if_received()
        self._observe(baseline, target, signals)

    def _listen(self, signals: OperatorSignals) -> tuple[FireplaceState, float]:
        """Return the latest matching frame and a conservative monotonic reception time."""
        rig = self.rig
        settings = rig.cfg.radio
        radio = rig.proflame()
        radio.start_session()
        noise = radio.listen(rig.cfg.timing.noise_floor_s, settings=settings)
        floor = statistics.median(dbm for _, dbm in noise.rssi) if noise.rssi else rig.cfg.thresholds.noise_floor_dbm
        signals.raise_if_received()
        if not rig.announce(
            "adjust_baseline",
            f"With the fire burning, make ONE LIGHT change on the OEM remote (up or down; not the flame). "
            f"Waiting up to {BASELINE_WAIT_S:g} s…\n",
        ):
            raise ValueError("could not display the baseline capture instruction")
        window_until = rig.clock() + BASELINE_WAIT_S
        while (started_at := rig.clock()) < window_until:
            signals.raise_if_received()
            report = radio.listen_for_transmission(
                window_until - started_at,
                settings=settings,
                floor_dbm=floor,
                checkpoint=signals.raise_if_received,
            )
            if report.overflows or report.gap_offsets:
                raise ValueError("receive data lost during the baseline; repeat")
            bursts, _ = decode_sample_bursts(report, settings.rx_oversample)
            for burst in reversed(bursts):
                for decoded in reversed(burst):
                    if decoded.frame.ecc_matches(self.record.profile):
                        # Capture setup makes this estimate earlier than the frame's actual reception.
                        elapsed = decoded.start_sample / (settings.rx_rate_bps * RX_RATE_MARGIN)
                        return decoded.frame.state(), started_at + elapsed
        raise ValueError("no matching OEM remote frame heard in the baseline window")

    def _target(self, baseline: FireplaceState) -> FireplaceState:
        """Validate the observed state and construct a one-level, power-preserving change."""
        if not baseline.power:
            raise ValueError("the observed baseline has power OFF; the fire must already be burning")
        features = self.rig.cfg.features
        if self.field != "flame" and not getattr(features, self.field):
            raise ValueError(f"this fireplace has no {self.field} function (configured features)")
        if self.field == "flame" and baseline.flame < MIN_FLAME_BEFORE_STEP_DOWN:
            raise ValueError(f"flame-down requires an observed flame level of at least {MIN_FLAME_BEFORE_STEP_DOWN}")
        level = getattr(baseline, self.field) + self.change
        if not 0 <= level <= LEVEL_MAX:
            raise ValueError(f"{self.field} cannot change one level from {getattr(baseline, self.field)}")
        target = replace(baseline, **{self.field: level})
        validate_transmit(target, features)
        return target

    def _observe(self, baseline: FireplaceState, target: FireplaceState, signals: OperatorSignals) -> None:
        rig = self.rig
        beep = (
            rig.prompt("adjust_beep", "Did the receiver beep? [y/n]: ", checkpoint=signals.raise_if_received).lower()
            == "y"
        )
        signals.raise_if_received()
        direction = "up" if self.change > 0 else "down"
        effect = rig.prompt(
            "adjust_effect",
            f"Did the {self.field} change one level {direction}? [y/n/? (can't tell)/off]: ",
            checkpoint=signals.raise_if_received,
        ).lower()
        signals.raise_if_received()
        self.result.add(
            "beep",
            Level.PASS if beep else Level.WARN,
            "receiver beeped" if beep else "receiver beep not confirmed",
        )
        if effect == "y":
            self.result.add("effect", Level.PASS, f"{self.field} changed one level {direction}")
        elif beep and effect == "?":
            self.result.add("effect", Level.WARN, "beep confirmed the state change; effect not seen")
            self.result.required -= {"effect"}
            self.result.confirmation = "the receiver beeped (effect not seen)"
        else:
            self.result.add("effect", Level.WARN, f"one-level {self.field} change not confirmed")
        if effect == "off":
            FlameTest.restore_off(rig, self.record, target, self.result, self.profile_path, signals)
            self.result.add(
                "coexistence",
                Level.INFO,
                "Set the OEM remote to OFF as well; its delayed re-send can restore power ON.",
            )
            return
        if not beep or effect not in {"y", "?"}:
            self.result.add(
                "diagnosis",
                Level.FAIL,
                "adjustment not confirmed",
                cause="power or range, receiver switch position, receiver batteries, or feature response",
                next_step="1) try --power 0 if within the local cap; 2) move the Pi closer; "
                "3) check the receiver switch is on REMOTE; 4) check the receiver batteries",
            )
        level = getattr(baseline, self.field)
        instruction = "" if effect == "y" else "If the fire is still burning and you saw the change, "
        action = "Make" if effect == "y" else "make"
        self.result.add(
            "coexistence",
            Level.INFO,
            f"The OEM remote still shows {self.field} {level}. {instruction}{action} the same change once "
            f"on the remote within 5 minutes so it agrees; otherwise its delayed re-send may restore "
            f"{self.field} {level}.",
        )

    def _report_possible_on(self) -> None:
        if self.flame_if_sent is not None:
            self.result.add(
                "possible_on",
                Level.WARN,
                f"possible ON at flame {self.flame_if_sent}",
                next_step="check the fireplace now and use the OEM remote or receiver switch if needed",
            )

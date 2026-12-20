# SPDX-License-Identifier: GPL-3.0-or-later
"""Explicit, bounded operator test with a mandatory restoration path.

Save possible ignition before sending. Session signals cancel ignition or observation
at checkpoints, and restoration keeps going through subsequent signals. The private
record retains possible ON until the operator confirms OFF.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum, auto
from pathlib import Path

from ..config import OFF_SEND_RESERVE_S
from ..proflame2.policy import CommandRejectedError
from ..proflame2.state import FireplaceState
from ..store import LearnedRecord
from . import command
from .constants import OFF_ATTEMPTS, OFF_CONFIRM_TIMEOUT_S
from .report import Level, StageResult
from .rig import Rig
from .signals import OperatorAbortError, OperatorSignals, collect_operator_signals


class FlameState(Enum):
    """States of the operator-run flame procedure (also used for light restoration)."""

    ARMED = auto()
    IGNITING = auto()
    AWAITING_EFFECT = auto()
    ABORTED = auto()
    RESTORING = auto()
    AWAITING_OFF_CONFIRMATION = auto()
    LIGHT_RESTORED = auto()
    OFF_CONFIRMED = auto()
    OFF_UNCONFIRMED = auto()
    OFF_FAILED = auto()


class FlameEvent(Enum):
    """Observed events that advance the procedure."""

    IGNITE = auto()
    TRANSMITTED = auto()
    ABORT = auto()
    RESTORE = auto()
    SENT_OFF = auto()
    RESTORED = auto()
    CONFIRMED = auto()
    UNANSWERED = auto()
    RETRY_OFF = auto()
    EXHAUSTED = auto()


TRANSITIONS = {
    (FlameState.ARMED, FlameEvent.ABORT): FlameState.ABORTED,
    (FlameState.ARMED, FlameEvent.IGNITE): FlameState.IGNITING,
    (FlameState.IGNITING, FlameEvent.TRANSMITTED): FlameState.AWAITING_EFFECT,
    (FlameState.IGNITING, FlameEvent.ABORT): FlameState.ABORTED,
    (FlameState.AWAITING_EFFECT, FlameEvent.ABORT): FlameState.ABORTED,
    (FlameState.IGNITING, FlameEvent.RESTORE): FlameState.RESTORING,
    (FlameState.AWAITING_EFFECT, FlameEvent.RESTORE): FlameState.RESTORING,
    (FlameState.ABORTED, FlameEvent.RESTORE): FlameState.RESTORING,
    (FlameState.RESTORING, FlameEvent.SENT_OFF): FlameState.AWAITING_OFF_CONFIRMATION,
    (FlameState.RESTORING, FlameEvent.RESTORED): FlameState.LIGHT_RESTORED,
    (FlameState.AWAITING_OFF_CONFIRMATION, FlameEvent.CONFIRMED): FlameState.OFF_CONFIRMED,
    (FlameState.AWAITING_OFF_CONFIRMATION, FlameEvent.UNANSWERED): FlameState.OFF_UNCONFIRMED,
    (FlameState.AWAITING_OFF_CONFIRMATION, FlameEvent.RETRY_OFF): FlameState.RESTORING,
    (FlameState.RESTORING, FlameEvent.EXHAUSTED): FlameState.OFF_FAILED,
}


def transition(state: FlameState, event: FlameEvent) -> FlameState:
    """Advance one legal transition; reject an event outside the procedure."""
    try:
        return TRANSITIONS[state, event]
    except KeyError as exc:
        raise ValueError(f"illegal flame-test transition: {state.name} + {event.name}") from exc


@dataclass(kw_only=True)
class FlameTest:
    """One armed test with its injected rig, limits and restoration state."""

    rig: Rig
    record: LearnedRecord
    target: FireplaceState
    restore: FireplaceState
    result: StageResult
    profile_path: Path
    question: str = ""
    on_seconds: float | None = None
    state: FlameState = field(default=FlameState.ARMED, init=False)
    _transition_faults: list[str] = field(default_factory=list, init=False)

    def advance(self, event: FlameEvent) -> None:
        """Apply the transition table to this procedure."""
        self.state = transition(self.state, event)

    @classmethod
    def restore_off(
        cls,
        rig: Rig,
        record: LearnedRecord,
        target: FireplaceState,
        result: StageResult,
        profile_path: Path,
        signals: OperatorSignals | None = None,
        *,
        retry_unanswered: bool = False,
    ) -> None:
        """Send and confirm OFF from either saved power state."""
        test = cls(
            rig=rig,
            record=record,
            target=target,
            restore=replace(target, power=False),
            result=result,
            profile_path=profile_path,
        )
        test.state = FlameState.RESTORING
        test._restore_with_retries(confirm_off=True, signals=signals, retry_unanswered=retry_unanswered)
        for fault in test._transition_faults:
            result.add("procedure_state", Level.FAIL, fault)

    def run(self) -> None:
        """Arm the command, then run the supervised attempt and restoration."""
        if self.restore.power:
            raise ValueError("command-stage restoration requires an OFF state")
        with collect_operator_signals() as signals:
            restore_at = None
            if self.target.power:
                duration = self.rig.cfg.safety.flame_duration(self.on_seconds)
                self.record.last_state, self.record.last_state_source = self.target, "commanded"
                if not command.save_state(self.record, self.profile_path, self.result, fail_level=Level.FAIL):
                    return
                restore_at = self.rig.clock() + duration - OFF_SEND_RESERVE_S
            self._attempt_and_restore(signals, restore_at)

    def _attempt_and_restore(self, signals: OperatorSignals, restore_at: float | None) -> None:
        interrupted = False
        sending_possible = False
        try:
            self.advance(FlameEvent.IGNITE)
            sending_possible = True
            self._ignite_and_observe(signals, restore_at)
        except (KeyboardInterrupt, OperatorAbortError) as exc:
            interrupted = True
            self._observe_transition(FlameEvent.ABORT, FlameState.ABORTED)
            self.result.add("interrupted", Level.WARN, f"interrupted ({str(exc) or type(exc).__name__}); restoring now")
        except Exception as exc:
            self.result.add("command_error", Level.FAIL, f"command interrupted by {type(exc).__name__}: {exc}")
        finally:
            if sending_possible:
                self._observe_transition(FlameEvent.RESTORE, FlameState.RESTORING)
                self._restore_with_retries(confirm_off=self.target.power)
        for fault in self._transition_faults:
            self.result.add("procedure_state", Level.FAIL, fault)
        if signals.first is not None and not interrupted:
            self.result.add(
                "interrupted",
                Level.WARN,
                f"{signals.first_signal} received during restoration",
                evidence={
                    "final_state": self.state.name,
                },
            )

    def _observe_transition(self, event: FlameEvent, observed: FlameState) -> None:
        # A state-accounting error cannot veto work already needed to make the appliance safe.
        try:
            self.advance(event)
            if self.state is not observed:
                raise ValueError(f"expected {observed.name}, reached {self.state.name}")
        except Exception as exc:
            self._transition_faults.append(f"{event.name}: {type(exc).__name__}: {exc}")
        finally:
            self.state = observed

    def _ignite_and_observe(self, signals: OperatorSignals, restore_at: float | None) -> None:
        def before_key(tx_budget: float) -> None:
            signals.raise_if_received()
            if (
                restore_at is not None
                and self.rig.clock() + tx_budget + self.rig.cfg.timing.state_timeout_s >= restore_at
            ):
                raise CommandRejectedError("flame deadline leaves insufficient time to send ON and begin OFF")

        signals.raise_if_received()
        outcome = command.send(
            self.rig, self.record, self.target, before_key=before_key, before_strobe=signals.raise_if_received
        )
        command.record_send(self.result, "tx", outcome)
        if not outcome.ok:
            return
        self.advance(FlameEvent.TRANSMITTED)
        self.record.last_state, self.record.last_state_source = self.target, "commanded"
        signals.raise_if_received()
        answer = self.rig.prompt("effect", self.question, checkpoint=signals.raise_if_received, deadline=restore_at)
        signals.raise_if_received()
        effect = answer.lower().startswith("y") and (restore_at is None or self.rig.clock() < restore_at)
        self.result.add(
            "effect",
            Level.PASS if effect else Level.FAIL,
            "fireplace acted on the command" if effect else "no effect confirmed",
            cause="" if effect else "reception, field mapping, or feature not fitted",
            next_step="" if effect else "compare our frame with an OEM capture of the same state",
        )

    def _restore_with_retries(
        self,
        *,
        confirm_off: bool,
        signals: OperatorSignals | None = None,
        retry_unanswered: bool = False,
    ) -> None:
        attempts = OFF_ATTEMPTS
        for attempt in range(1, attempts + 1):
            if signals is not None:
                signals.raise_if_received()
            outcome = self._send_restore(signals)
            if signals is not None:
                signals.raise_if_received()
            if not outcome.ok:
                command.record_send(self.result, f"restore_attempt{attempt}", outcome, fail_level=Level.WARN)
                if attempt < attempts:
                    self.rig.sleep(self.rig.cfg.timing.retry_pause_s)
                continue
            if not confirm_off:
                command.record_send(self.result, "restore", outcome)
                self._observe_transition(FlameEvent.RESTORED, FlameState.LIGHT_RESTORED)
                self._save_restored()
                return
            if self._confirm_restored(outcome, attempt, signals, retry_unanswered=retry_unanswered):
                return
        self._observe_transition(FlameEvent.EXHAUSTED, FlameState.OFF_FAILED)
        self.result.add(
            "restore",
            Level.FAIL,
            "COULD NOT CONFIRM OFF: turn the fire off with the OEM remote or the receiver switch NOW",
        )

    def _send_restore(self, signals: OperatorSignals | None) -> command.SendOutcome:
        try:
            if signals is None:
                return command.send(self.rig, self.record, self.restore)
            return command.send(self.rig, self.record, self.restore, before_strobe=signals.raise_if_received)
        except Exception as exc:
            # Keep trying if an unexpected adapter failure escaped the normal send outcome.
            return command.SendOutcome(ok=False, message=f"restore send failed: {type(exc).__name__}: {exc}")

    def _confirm_restored(
        self,
        outcome: command.SendOutcome,
        attempt: int,
        signals: OperatorSignals | None,
        *,
        retry_unanswered: bool,
    ) -> bool:
        self._observe_transition(FlameEvent.SENT_OFF, FlameState.AWAITING_OFF_CONFIRMATION)
        try:
            answer = (
                self.rig.prompt(
                    "off_confirm",
                    "Type OFF once you see the fire is out (n re-sends OFF): ",
                    OFF_CONFIRM_TIMEOUT_S,
                    checkpoint=None if signals is None else signals.raise_if_received,
                )
                .strip()
                .lower()
            )
        except Exception as exc:
            self._retry_unconfirmed(attempt, f"OFF confirmation failed: {type(exc).__name__}: {exc}")
            return False
        if signals is not None:
            signals.raise_if_received()
        if answer == "off":
            command.record_send(self.result, "restore", outcome)
            self._observe_transition(FlameEvent.CONFIRMED, FlameState.OFF_CONFIRMED)
            self.result.add(
                "off_confirmed",
                Level.PASS,
                "operator confirmed the fire is OFF",
                evidence={
                    "procedure_state": self.state.name,
                },
            )
            self._save_restored()
            return True
        if not answer and not retry_unanswered:
            command.record_send(self.result, "restore", outcome)
            self.result.add(
                "off_confirmed",
                Level.WARN,
                "OFF sent, but not confirmed by the operator (no answer)",
                next_step="check the fireplace now; use the OEM remote or receiver switch if needed",
            )
            self._observe_transition(FlameEvent.UNANSWERED, FlameState.OFF_UNCONFIRMED)
            return True
        message = "operator reports the fire is still ON" if answer in {"n", "no"} else "OFF was not confirmed"
        self._retry_unconfirmed(attempt, message)
        return False

    def _retry_unconfirmed(self, attempt: int, message: str) -> None:
        self.result.add(
            f"restore_attempt{attempt}",
            Level.WARN,
            message + ("; re-sending OFF" if attempt < OFF_ATTEMPTS else ""),
        )
        self._observe_transition(FlameEvent.RETRY_OFF, FlameState.RESTORING)

    def _save_restored(self) -> None:
        self.record.last_state, self.record.last_state_source = self.restore, "commanded"
        command.save_state(self.record, self.profile_path, self.result)

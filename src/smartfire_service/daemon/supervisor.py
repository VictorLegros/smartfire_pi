# SPDX-License-Identifier: GPL-3.0-or-later
"""Serialize commands, restart state, and fail-safes around one radio session.

Convert driver errors to failed results and persistence errors to status faults.
The daemon entry point handles uncaught startup and runtime errors.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from enum import Enum, auto
from threading import Condition
from typing import Protocol

from smartfire import CommandRejectedError, Features, FireplaceError, FireplaceState, SelfTest, SendResult

from .. import __version__
from ..policy import (
    ACCEPTED,
    DAEMON_ACTOR,
    NO_STATE,
    NOT_ON,
    OUT_OF_RANGE,
    UNSUPPORTED,
    Decision,
    Tracked,
    after_send,
    allowed,
    connectivity_deadline,
    decide,
    max_run_deadline,
)
from ..protocol import BAD_REQUEST, CHECK_IN, FORBIDDEN, GET_STATE, OFF, OPS, STEP, TURN_ON, Request, response
from .config import Settings
from .probe import ProbeMonitor
from .storage import Saved, Storage, timestamp

LOG = logging.getLogger(__name__)
OFF_WAIT_POLL_S = 0.1  # Check for shutdown during the wait between OFF bursts.
FAILSAFE_CONNECTIVITY = "failsafe:connectivity"
FAILSAFE_MAX_RUN = "failsafe:max_run"
FAILSAFE_OFF_RETRY = "failsafe:off_retry"
OFF_FAILED = "off_failed"
SEND_FAILED = "send_failed"
STOPPING = "stopping"
SENT = "sent"
RADIO_FAULT = "radio_fault"
VISIBLE_FEATURES = ("light", "fan", "front", "aux")
REFUSALS = {
    BAD_REQUEST: "Unknown operation",
    NO_STATE: "No command has been sent yet",
    NOT_ON: "The fireplace is commanded OFF",
    UNSUPPORTED: "This fireplace does not have that feature",
    OUT_OF_RANGE: "The requested step is outside the allowed range",
}
SEND_ERRORS = {
    OFF_FAILED: "No OFF burst was confirmed sent",
    SEND_FAILED: "The burst was not confirmed sent",
    STOPPING: "The daemon is stopping",
}


class RadioSession(Protocol):
    """Expose the command and readback operations used by the supervisor."""

    def send(self, state: FireplaceState) -> SendResult:
        """Send one burst for the requested state."""
        ...

    def self_test(self) -> SelfTest:
        """Read back the radio configuration without transmitting."""
        ...


@dataclass(frozen=True)
class OffAttempt:
    """Identify a fail-safe deadline and count the retries already attempted."""

    trigger: str
    deadline: float
    retries: int = 0


class RetryState(Enum):
    """Describe a pending attempt against the current fail-safe deadline."""

    CURRENT = auto()
    STALE = auto()


class Supervisor:
    """Serialize radio commands, fail-safe actions, state, and audit updates."""

    def __init__(
        self,
        settings: Settings,
        features: Features,
        radio_factory: Callable[[], AbstractContextManager[RadioSession]],
        network: ProbeMonitor,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.features = features
        self.policy = replace(settings.policy, features=features)
        self.radio_factory = radio_factory
        self.network = network
        self.clock = clock
        self.sleep = sleep
        self._turn = Condition()
        self._next_turn = 0
        self._serving_turn = 0
        self.storage = Storage(settings.paths.state_dir)
        self.tracked = Tracked()
        self.started_at = timestamp()
        self.commanded_at_wall: str | None = None
        self.last_action: dict[str, object] | None = None
        self.radio: RadioSession | None = None
        self.radio_context = ExitStack()
        self.radio_fault = False
        self.state_fault = False
        self.audit_fault = False
        self.off_failed = False
        self._off_retry: OffAttempt | None = None
        self.attempted_deadlines: dict[str, float] = {}
        self.next_radio_check = 0.0
        self.stopping = False

    @contextmanager
    def _serialized(self) -> Iterator[None]:
        # A tick may overrun its interval. Give waiting commands their turn before another tick can start.
        with self._turn:
            ticket = self._next_turn
            self._next_turn += 1
            self._turn.wait_for(lambda: ticket == self._serving_turn)
        try:
            yield
        finally:
            with self._turn:
                self._serving_turn += 1
                self._turn.notify_all()

    def start(self) -> None:
        """Load the last commanded state and check the radio at startup."""
        if not self.settings.connectivity.enabled:
            LOG.warning("connectivity fail-safe is disabled")
        try:
            saved = self.storage.load()
        except (OSError, ValueError, TypeError, RecursionError):
            LOG.warning("could not read saved fireplace state")
            saved = Saved()
        now = self.clock()
        commanded_at = None
        on_at = None
        if saved.state is not None:
            if saved.commanded_at is not None:
                age = (datetime.now(UTC) - datetime.fromisoformat(saved.commanded_at)).total_seconds()
                commanded_at = now - max(0.0, age)
            if saved.state.power:
                on_at = now
        self.commanded_at_wall = saved.commanded_at
        self.tracked = Tracked(
            state=saved.state,
            commanded_at=commanded_at,
            on_at=on_at,
        )
        self._check_radio(reopen=True)

    def request(self, request: Request, uid: int | None) -> dict[str, object]:
        """Apply policy, audit the command, and return current status."""
        with self._serialized():
            if not self.stopping and request.op in (TURN_ON, STEP, CHECK_IN):
                self._check_deadlines()
            decision = decide(self.tracked, request, self.policy)
            code = None if decision.accept else decision.code
            message = REFUSALS.get(decision.code, "")
            tx: SendResult | None = None
            if self.stopping:
                code, message = STOPPING, SEND_ERRORS[STOPPING]
            elif decision.accept:
                tx = self._apply(request, decision, uid)
                if tx is not None and tx.sent:
                    self._set_retry()
                    self.off_failed = False
                elif tx is not None:
                    code = tx.detail
                    message = SEND_ERRORS[code]
            if request.op != GET_STATE or code is not None:
                self._record(request.actor, uid, request.op, request.args, code or decision.code, tx)
            return response(self._status(self.clock()), code, message)

    def bad_request(self, uid: int | None, message: str) -> dict[str, object]:
        """Audit an unparseable request and return a protocol error."""
        with self._serialized():
            self._record("unparsed", uid, None, {}, BAD_REQUEST, None)
            return response(self._status(self.clock()), BAD_REQUEST, message)

    def forbidden(self, uid: int | None) -> dict[str, object]:
        """Audit an unauthorized peer and return an error without status."""
        with self._serialized():
            self._record("unauthorized", uid, None, {}, FORBIDDEN, None)
            return response({}, FORBIDDEN, "Peer is not authorized")

    def _apply(self, request: Request, decision: Decision, uid: int | None) -> SendResult | None:
        if request.op == CHECK_IN:
            self.tracked = replace(self.tracked, last_check_in_at=self.clock())
            if self._off_retry is not None and self._off_retry.trigger == FAILSAFE_MAX_RUN:
                self._set_retry()
        if decision.target is None:
            return None
        if request.op == OFF:
            return self._send_off(decision.target)
        return self._send_on(request, decision.target, uid)

    def _send_on(self, request: Request, target: FireplaceState, uid: int | None) -> SendResult:
        target = self._supported_target(target)
        LOG.info("authorized command op=%s args=%s actor=%s peer_uid=%s", request.op, request.args, request.actor, uid)
        if self.stopping:
            return SendResult(sent=False, airtime_s=0.0, detail=STOPPING)
        result = self._send(target)
        if result.sent:
            self._after_send(target, turn_on=request.op == TURN_ON)
            return result
        return SendResult(sent=False, airtime_s=result.airtime_s, detail=SEND_FAILED)

    def _supported_target(self, target: FireplaceState) -> FireplaceState:
        # A local configuration change can disable a feature in the last commanded state.
        defaults = FireplaceState()
        disabled = {field: getattr(defaults, field) for field, enabled in asdict(self.features).items() if not enabled}
        return replace(target, thermostat=False, **disabled)

    def _send(self, target: FireplaceState) -> SendResult:
        try:
            result = (
                self.radio.send(target)
                if self.radio is not None
                else SendResult(sent=False, airtime_s=0.0, detail="radio unavailable")
            )
        except (CommandRejectedError, FireplaceError, OSError):
            result = SendResult(sent=False, airtime_s=0.0, detail="radio command failed")
        if not result.sent:
            self.radio_fault = True
        return result

    def _after_send(self, target: FireplaceState, *, turn_on: bool = False) -> None:
        self.tracked = after_send(self.tracked, target, self.clock(), turn_on=turn_on)
        self.commanded_at_wall = timestamp()
        self._persist()

    def _send_off(self, target: FireplaceState) -> SendResult:
        target = self._supported_target(target)
        sent, airtime = False, 0.0
        next_burst = self.clock()
        for _ in range(self.policy.off_repeats):
            if not self._wait_for_off(next_burst):
                break
            result = self._send(target)
            if result.sent:
                self._after_send(target)
            sent = sent or result.sent
            airtime += result.airtime_s
            next_burst = self.clock() + self.policy.off_repeat_spacing_s
        self.off_failed = not sent
        return SendResult(sent=sent, airtime_s=airtime, detail=SENT if sent else OFF_FAILED)

    def _wait_for_off(self, ready_at: float) -> bool:
        while not self.stopping:
            remaining = ready_at - self.clock()
            if remaining <= 0:
                return True
            self.sleep(min(remaining, OFF_WAIT_POLL_S))
        return False

    def _failsafe_off(self, attempt: OffAttempt, state: FireplaceState) -> None:
        target = replace(state, power=False, thermostat=False)
        result = self._send_off(target)
        self._set_retry(None if result.sent else attempt)
        actor = FAILSAFE_OFF_RETRY if attempt.retries else attempt.trigger
        self._record(actor, None, OFF, {}, ACCEPTED if result.sent else OFF_FAILED, result)

    def _set_retry(self, failed: OffAttempt | None = None) -> None:
        # Only a failed burst batch with budget left can leave a retry pending.
        self._off_retry = (
            replace(failed, retries=failed.retries + 1)
            if failed is not None and failed.retries < self.policy.off_retry_max
            else None
        )

    @staticmethod
    def _retry_state(pending: OffAttempt, deadlines: dict[str, float | None], now: float) -> RetryState:
        if pending.deadline == deadlines[pending.trigger] and pending.deadline <= now:
            return RetryState.CURRENT
        return RetryState.STALE

    def _check_radio(self, *, reopen: bool) -> None:
        was_faulted = self.radio_fault
        if reopen:
            self.close_radio()
            try:
                self.radio = self.radio_context.enter_context(self.radio_factory())
            except (FireplaceError, OSError, ValueError, TypeError, KeyError, RecursionError):
                self.radio = None
        try:
            self.radio_fault = self.radio is None or not self.radio.self_test().ok
        except (FireplaceError, OSError):
            self.radio_fault = True
        self.next_radio_check = self.clock() + self.settings.radio.self_test_interval_s
        if self.radio_fault != was_faulted:
            code = RADIO_FAULT if self.radio_fault else "radio_recovered"
            self._record(DAEMON_ACTOR, None, "self_test", {}, code, None)
            if self.radio_fault:
                LOG.warning("radio self-test failed")

    def tick(self) -> None:
        """Poll connectivity, check radio health, and process due fail-safes."""
        with self._serialized():
            if self.stopping:
                return
            self.network.tick(self.clock())
            if self.radio_fault or self.clock() >= self.next_radio_check:
                self._check_radio(reopen=self.radio_fault)
            if self.state_fault:
                self._persist()
            self._check_deadlines(retry=True)

    def _check_deadlines(self, *, retry: bool = False) -> None:
        state = self.tracked.state
        if self.stopping or state is None or not state.power:
            self._set_retry()
            return
        now = self.clock()
        deadlines = {
            FAILSAFE_CONNECTIVITY: self._connectivity_deadline(),
            FAILSAFE_MAX_RUN: self._max_run_deadline(),
        }
        pending = self._off_retry
        if pending is not None:
            if self._retry_state(pending, deadlines, now) == RetryState.CURRENT:
                if retry:
                    self._failsafe_off(pending, state)
                return
            self._set_retry()
        for actor, deadline in deadlines.items():
            # Exhausting retries consumes this deadline only. A later deadline gets its own attempts.
            if deadline is not None and deadline <= now and self.attempted_deadlines.get(actor) != deadline:
                self.attempted_deadlines[actor] = deadline
                self._failsafe_off(OffAttempt(actor, deadline), state)
                return

    def stop(self) -> None:
        """Stop accepting commands, persist state, and close the radio."""
        self.stopping = True
        with self._serialized():
            try:
                self._persist()
            finally:
                self.close_radio()

    def close_radio(self) -> None:
        """Release the current radio session and log cleanup failures."""
        self.radio = None
        try:
            self.radio_context.close()
        except (OSError, RuntimeError):
            LOG.warning("radio cleanup reported an error")

    def _persist(self) -> None:
        try:
            self.storage.save(Saved(self.tracked.state, self.commanded_at_wall), timestamp())
        except OSError:
            if not self.state_fault:
                LOG.error("could not persist fireplace state")
            self.state_fault = True
        else:
            self.state_fault = False

    def _audit_failure(self) -> None:
        if not self.audit_fault:
            LOG.error("could not write command audit")
        self.audit_fault = True

    def _record(
        self,
        actor: str,
        uid: int | None,
        op: str | None,
        args: dict[str, str | int],
        decision: str,
        tx: SendResult | None,
    ) -> None:
        at = timestamp()
        result = decision if tx is None else (SENT if tx.sent else "failed")
        if op in OPS and op != GET_STATE:
            self.last_action = {"op": op, "actor": actor, "at": at, "result": result}
        try:
            self.storage.audit(
                {
                    "at": at,
                    "actor": actor,
                    "peer_uid": uid,
                    "op": op,
                    "args": args,
                    "decision": decision,
                    "tx": None if tx is None else {"sent": tx.sent, "airtime_s": tx.airtime_s},
                    "state": self._visible_state(),
                }
            )
        except OSError:
            self._audit_failure()
            LOG.info(
                "command audit fallback op=%s args=%s actor=%s peer_uid=%s decision=%s result=%s",
                op,
                args,
                actor,
                uid,
                decision,
                result,
            )
        else:
            self.audit_fault = False

    def _fault(self) -> str | None:
        if self.off_failed:
            return OFF_FAILED
        if self.radio_fault:
            return RADIO_FAULT
        if self.state_fault or self.audit_fault:
            return "storage_fault"
        return None

    def _visible_state(self) -> dict[str, object] | None:
        state = self.tracked.state
        if state is None:
            return None
        visible: dict[str, object] = {"power": state.power, "flame": state.flame}
        visible.update(
            {field: getattr(state, field) for field in self._visible_features() if getattr(self.features, field)}
        )
        return visible

    def _visible_features(self) -> dict[str, bool]:
        return {field: getattr(self.features, field) for field in VISIBLE_FEATURES}

    def _connectivity_deadline(self) -> float | None:
        config = self.settings.connectivity
        return (
            connectivity_deadline(self.tracked.on_at, self.network.first_down_at, config.window_s)
            if config.enabled
            else None
        )

    def _max_run_deadline(self) -> float | None:
        config = self.settings.max_run
        return max_run_deadline(self.tracked, config.max_run_s) if config.enabled else None

    def _status(self, now: float) -> dict[str, object]:
        tracked = self.tracked
        down_at = self.network.first_down_at
        connectivity = self.settings.connectivity
        connection_deadline = self._connectivity_deadline()
        max_run_deadline = self._max_run_deadline()
        return {
            "state": self._visible_state(),
            "age_s": None if tracked.commanded_at is None else round(max(0.0, now - tracked.commanded_at), 3),
            "allowed": allowed(tracked, self.policy),
            "failsafe": {
                "connectivity": {
                    "enabled": connectivity.enabled,
                    "online": self.network.online,
                    "down_for_s": None if down_at is None else max(0.0, now - down_at),
                    "off_in_s": None if connection_deadline is None else max(0.0, connection_deadline - now),
                    "window_s": connectivity.window_s,
                },
                "max_run": {
                    "enabled": self.settings.max_run.enabled,
                    "off_in_s": None if max_run_deadline is None else max(0.0, max_run_deadline - now),
                },
            },
            "fault": self._fault(),
            "last_action": self.last_action,
            "features": self._visible_features(),
            "daemon": {"version": __version__, "started_at": self.started_at},
        }

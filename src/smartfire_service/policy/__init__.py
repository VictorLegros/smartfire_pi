# SPDX-License-Identifier: GPL-3.0-or-later
"""Evaluate transitions and deadlines without I/O.

Policy refusals are Decision values. Callers validate the request at ingress.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from smartfire import LEVEL_MAX, Features, FireplaceState

from ..protocol import BAD_REQUEST, CHECK_IN, GET_STATE, OFF, STEP, STEP_DIRECTIONS, STEP_FIELDS, TURN_ON, Request

ACCEPTED = "accepted"
NO_STATE = "no_state"
NOT_ON = "not_on"
UNSUPPORTED = "unsupported"
OUT_OF_RANGE = "out_of_range"
DAEMON_ACTOR = "daemon"


@dataclass(frozen=True)
class PolicyConfig:
    """Hold transition settings, retry bounds, and supported features."""

    off_repeats: int = 2
    off_repeat_spacing_s: float = 2.5
    off_retry_max: int = 10
    features: Features = field(default_factory=Features)
    turn_on_light: int | None = None
    turn_on_fan: int | None = None


@dataclass(frozen=True)
class Tracked:
    """Hold the last commanded state and monotonic times relevant to policy."""

    state: FireplaceState | None = None
    commanded_at: float | None = None
    last_turn_on_at: float | None = None
    on_at: float | None = None
    last_check_in_at: float | None = None


@dataclass(frozen=True)
class Decision:
    """Describe whether a request was accepted and any resulting radio target."""

    accept: bool
    code: str
    target: FireplaceState | None = None


def decide(tracked: Tracked, request: Request, cfg: PolicyConfig) -> Decision:
    """Evaluate one request against the last commanded state and configured features."""
    state = tracked.state
    if request.op == OFF:
        target = replace(state or FireplaceState(), power=False, thermostat=False)
        return Decision(accept=True, code=ACCEPTED, target=target)
    if request.op in (CHECK_IN, GET_STATE):
        return Decision(accept=True, code=ACCEPTED)
    if request.op == TURN_ON:
        state = state or FireplaceState()
        target = replace(
            state,
            power=True,
            flame=LEVEL_MAX,
            light=state.light if cfg.turn_on_light is None else cfg.turn_on_light,
            fan=state.fan if cfg.turn_on_fan is None else cfg.turn_on_fan,
            thermostat=False,
        )
        return Decision(accept=True, code=ACCEPTED, target=target)
    if request.op != STEP:
        return Decision(accept=False, code=BAD_REQUEST)

    if state is None:
        return Decision(accept=False, code=NO_STATE)
    if not state.power:
        return Decision(accept=False, code=NOT_ON)
    field = request.field
    if field is None or (field != "flame" and not getattr(cfg.features, field)):
        return Decision(accept=False, code=UNSUPPORTED)
    level = getattr(state, field) + request.delta
    # Zero is OFF for the auxiliary levels. A running flame cannot step to zero.
    if not (1 if field == "flame" else 0) <= level <= LEVEL_MAX:
        return Decision(accept=False, code=OUT_OF_RANGE)
    return Decision(accept=True, code=ACCEPTED, target=replace(state, **{field: level}))


def allowed(tracked: Tracked, cfg: PolicyConfig) -> dict[str, object]:
    """Report the remote controls available from the current commanded state."""
    return {
        TURN_ON: True,
        OFF: True,
        CHECK_IN: True,
        STEP: {
            field: {
                direction: decide(tracked, Request(STEP, DAEMON_ACTOR, field, delta), cfg).accept
                for direction, delta in STEP_DIRECTIONS.items()
            }
            for field in STEP_FIELDS
        },
    }


def after_send(tracked: Tracked, target: FireplaceState, now: float, *, turn_on: bool = False) -> Tracked:
    """Update tracked state and timer anchors after a confirmed burst."""
    on_at = tracked.on_at
    if not target.power:
        on_at = None
    elif on_at is None:
        on_at = now
    return replace(
        tracked,
        state=target,
        commanded_at=now,
        on_at=on_at,
        last_turn_on_at=now if turn_on else tracked.last_turn_on_at,
    )


def connectivity_deadline(on_at: float | None, first_down_at: float | None, window_s: float) -> float | None:
    """Return when the current outage and ON interval require OFF."""
    if on_at is None or first_down_at is None:
        return None
    return max(on_at, first_down_at) + window_s


def max_run_deadline(tracked: Tracked, max_run_s: float) -> float | None:
    """Return the current max-run deadline if the fireplace is commanded ON."""
    if tracked.on_at is None:
        return None
    since = max(at for at in (tracked.on_at, tracked.last_turn_on_at, tracked.last_check_in_at) if at is not None)
    return since + max_run_s

# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure transition rows, refusal codes, and boundary conditions."""

from dataclasses import replace

import pytest

from smartfire import Features, FireplaceState
from smartfire_service.policy import PolicyConfig, Tracked, allowed, decide
from smartfire_service.protocol import Request

NOW = 100_000
CONFIG = PolicyConfig()
ACTIVE = Tracked(FireplaceState(power=True, flame=3, light=4, fan=2), commanded_at=NOW - 10, on_at=NOW - 10)


@pytest.mark.parametrize(
    ("overrides", "field", "delta", "code"),
    [
        ({"state": None}, "flame", -1, "no_state"),
        ({"state": FireplaceState()}, "flame", 1, "not_on"),
        ({}, "light", -1, "unsupported"),
        ({"state": FireplaceState(power=True, flame=1)}, "flame", -1, "out_of_range"),
        ({"state": FireplaceState(power=True, flame=6)}, "flame", 1, "out_of_range"),
        ({"state": FireplaceState(power=True, flame=2)}, "fan", -1, "out_of_range"),
        ({"state": FireplaceState(power=True, flame=2, fan=6)}, "fan", 1, "out_of_range"),
    ],
)
def test_step_refusals(overrides, field, delta, code):
    decision = decide(
        replace(ACTIVE, **overrides),
        Request("step", "test", field, delta),
        replace(CONFIG, features=Features(light=False)),
    )
    assert (decision.accept, decision.code, decision.target) == (False, code, None)


@pytest.mark.parametrize(
    "tracked",
    [
        Tracked(),
        replace(ACTIVE, commanded_at=0),
        replace(ACTIVE, state=replace(ACTIVE.state, front=True, aux=True)),
        replace(ACTIVE, state=FireplaceState(power=False, flame=1, light=4, fan=2)),
    ],
)
def test_explicit_ignition_sets_max_and_preserves_other_levels(tracked):
    decision = decide(tracked, Request("turn_on", "test"), CONFIG)
    assert decision.accept
    assert decision.target == replace(tracked.state or FireplaceState(), power=True, flame=6, thermostat=False)


@pytest.mark.parametrize(
    ("light", "fan", "expected_remembered", "expected_first"),
    [(6, None, (6, 2), (6, 0)), (None, 0, (4, 0), (0, 0)), (0, 4, (0, 4), (0, 4))],
)
def test_turn_on_applies_only_configured_levels(light, fan, expected_remembered, expected_first):
    config = replace(CONFIG, turn_on_light=light, turn_on_fan=fan)
    remembered = replace(ACTIVE.state, power=False, front=True, aux=True, cpi=True, thermostat=True)
    for state, (expected_light, expected_fan) in ((remembered, expected_remembered), (None, expected_first)):
        decision = decide(Tracked(state), Request("turn_on", "test"), config)
        assert decision.accept
        assert decision.target == replace(
            state or FireplaceState(), power=True, flame=6, light=expected_light, fan=expected_fan, thermostat=False
        )


@pytest.mark.parametrize("field", ["flame", "light", "fan"])
@pytest.mark.parametrize("delta", [-1, 1])
def test_allowed_steps_change_only_one_field_regardless_of_age(field, delta):
    tracked = replace(ACTIVE, commanded_at=0)
    config = replace(CONFIG, turn_on_light=0, turn_on_fan=4)
    decision = decide(tracked, Request("step", "test", field, delta), config)
    assert decision.accept
    assert decision.target == replace(tracked.state, **{field: getattr(tracked.state, field) + delta})


@pytest.mark.parametrize("tracked", [Tracked(), ACTIVE])
def test_unexpected_operation_cannot_step_or_produce_a_target(tracked):
    decision = decide(tracked, Request("unexpected", "test", "flame", 1), CONFIG)
    assert (decision.accept, decision.code, decision.target) == (False, "bad_request", None)


@pytest.mark.parametrize("op", ["off", "get_state", "check_in"])
def test_shutdown_and_non_transmitting_ops_always_accepted(op):
    tracked = replace(
        ACTIVE,
        state=FireplaceState(power=True, flame=1, light=4, fan=2, thermostat=True),
    )
    config = replace(CONFIG, turn_on_light=0, turn_on_fan=4)
    decision = decide(tracked, Request(op, "test"), config)
    assert decision.accept
    assert decision.target == (replace(tracked.state, power=False, thermostat=False) if op == "off" else None)


def test_allowed_exposes_each_direction_and_respects_feature_flags():
    tracked = replace(ACTIVE, state=FireplaceState(power=True, flame=6, fan=0))
    result = allowed(tracked, replace(CONFIG, features=Features(light=False)))
    assert result == {
        "turn_on": True,
        "off": True,
        "check_in": True,
        "step": {
            "flame": {"up": False, "down": True},
            "light": {"up": False, "down": False},
            "fan": {"up": True, "down": False},
        },
    }
    assert not any(direction for row in allowed(Tracked(), CONFIG)["step"].values() for direction in row.values())

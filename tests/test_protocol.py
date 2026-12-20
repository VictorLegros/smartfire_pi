# SPDX-License-Identifier: GPL-3.0-or-later
"""Protocol tests. Vectors: SmartFire README worked example (its remote serial 0x257A02 is public in
the upstream README), cross-checked against HACS-Proflame2 during the 2026-12-18 audit."""

import itertools
import random

import pytest

from smartfire.config import Thresholds
from smartfire.proflame2.codec import (
    Frame,
    burst_chips,
    bytes_to_bits,
    chips_to_bytes,
    derive_cd,
    ecc_byte,
    frame_chips,
    word_symbols,
)
from smartfire.proflame2.decoder import find_frames, group_bursts, runs, samples_to_chips, scan_frames
from smartfire.proflame2.layout import CHIPS_PER_FRAME, CHIPS_PER_WORD
from smartfire.proflame2.learning import learn_profile
from smartfire.proflame2.policy import CommandRejectedError, encode_for_transmit, validate_transmit
from smartfire.proflame2.remote import RemoteProfile
from smartfire.proflame2.state import Features, FireplaceState

README_PROFILE = RemoteProfile(0x257A02, 0xD, 0x0, 0x0, 0x7)
README_STATE = FireplaceState(power=True, flame=2, light=5, fan=6, front=True)
# README "AM Demodulated Bit String" (181 chips: the final low chip of the last end guard is missing).
README_BITS = (
    "1110010110010110011010011011100110101010011001011010111001010101010110010110101110011001100101"
    "011001101011101010100101011001010110111001010101011001010110101110011010011001101001101"
)


@pytest.mark.parametrize(
    ("state", "words"),
    [
        (README_STATE, "257a0251e2046b"),
        (FireplaceState(), "257a020000d007"),
        (FireplaceState(power=True, flame=1), "257a020101f126"),
        (FireplaceState(power=True, flame=6, light=6, fan=6, front=True, aux=True, cpi=True), "257a02e1eedfe7"),
    ],
)
def test_encode_words(state, words):
    assert Frame.encode(state, README_PROFILE).hex() == words


@pytest.mark.parametrize(
    ("state", "air"),
    [
        (README_STATE, "e59669b9aa65ae55596b99959aea9595b95595ae699a680000"),
        (FireplaceState(), "e59669b9aa65ae55596b955556e55555ba9955ae556a680000"),
    ],
)
def test_air_bytes_match_upstream_encoder(state, air):
    # Upstream sent each frame followed by 9 'Z' symbols (18 low chips).
    chips = burst_chips(Frame.encode(state, README_PROFILE), copies=1, gap_chips=18)
    assert chips_to_bytes(chips).hex() == air


def test_readme_bit_string_decodes_including_truncated_end():
    chips = [int(c) for c in README_BITS]
    assert len(chips) == CHIPS_PER_FRAME - 1
    found = find_frames(chips)
    assert len(found) == 1 and found[0].truncated_end
    assert found[0].frame.hex() == "257a0251e2046b"
    assert found[0].frame.state() == README_STATE  # power ON, thermostat OFF (README's label is swapped)
    assert frame_chips(found[0].frame) == [*chips, 0]


def test_exhaustive_round_trip():
    count = 0
    for power, flame, light, fan, front, aux, cpi in itertools.product(
        (False, True), range(7), range(7), range(7), (False, True), (False, True), (False, True)
    ):
        state = FireplaceState(power, flame, light, fan, front, aux, cpi)
        frame = Frame.encode(state, README_PROFILE)
        assert [d.frame for d in find_frames(frame_chips(frame))] == [frame]
        assert frame.state() == state and frame.ecc_matches(README_PROFILE)
        count += 1
    assert count == 5488


def test_derive_cd_inverts_ecc():
    for cmd, c, d in itertools.product(range(256), range(16), range(16)):
        assert derive_cd(cmd, ecc_byte(cmd, c, d)) == (c, d)


def test_burst_layout_and_grouping():
    frame = Frame.encode(README_STATE, README_PROFILE)
    chips = burst_chips(frame)  # 5 copies, 12-chip gaps
    assert len(chips) == 5 * (CHIPS_PER_FRAME + 12)
    assert len(chips_to_bytes(chips)) == 122  # ~406 ms at 2400 chips/s
    found = find_frames([0] * 40 + chips + [0] * 40)
    assert len(found) == 5 and len(group_bursts(found)) == 1


def test_burst_must_fit_one_packet():
    with pytest.raises(ValueError):
        burst_chips(Frame.encode(README_STATE, README_PROFILE), copies=10, gap_chips=64)


def test_oversampled_jittered_samples_decode():
    rng = random.Random(7)
    frame = Frame.encode(README_STATE, README_PROFILE)
    chips = [0] * 30 + burst_chips(frame, copies=2) + [0] * 30
    samples: list[int] = []
    for value, run in runs(chips):
        samples += [value] * max(1, run * 4 + rng.choice((-1, 0, 1)))  # +/- one sample of edge jitter
    assert [d.frame for d in find_frames(samples_to_chips(samples, 4))] == [frame, frame]
    assert samples_to_chips(bytes_to_bits(chips_to_bytes(chips)), 1)[: len(chips)] == chips


@pytest.mark.parametrize(("run", "chips"), [(2, 1), (6, 2), (10, 3), (14, 4)])
def test_samples_to_chips_rounds_half_up(run, chips):
    assert len(samples_to_chips([1] * run, 4)) == chips  # 1.5 -> 2, 2.5 -> 3, 3.5 -> 4


def _corrupt(chips, index):
    out = list(chips)
    out[index] ^= 1
    return out


@pytest.mark.parametrize(
    ("index", "reason"),
    [
        (CHIPS_PER_WORD * 3 + 2 + 2 * 5, "word4_bad_manchester"),
        (CHIPS_PER_WORD * 2, "word3_no_sync"),
    ],
)
def test_scan_stats_explain_rejections(index, reason):
    chips = _corrupt(frame_chips(Frame.encode(README_STATE, README_PROFILE)), index)
    frames, stats = scan_frames(chips)
    assert frames == [] and stats.failures[reason] == 1


@pytest.mark.parametrize(
    ("symbol", "reason"), [(1, "word2_bad_guard"), (10, "word2_bad_pad"), (11, "word2_bad_parity")]
)
def test_scan_rejects_bad_guard_pad_parity(symbol, reason):
    chips = frame_chips(Frame.encode(README_STATE, README_PROFILE))
    base = CHIPS_PER_WORD + 2 * symbol  # word 2, symbol position (0 = sync)
    chips[base], chips[base + 1] = chips[base + 1], chips[base]  # flip one symbol, keep it valid Manchester
    frames, stats = scan_frames(chips)
    assert frames == [] and stats.failures[reason] == 1


def _frames(states, profile=README_PROFILE):
    return [Frame.encode(s, profile) for s in states]


def test_learn_profile_with_gates():
    states = [FireplaceState(), FireplaceState(power=True, flame=1), FireplaceState(power=True, flame=2, light=3)]
    result = learn_profile(_frames(states), Thresholds())
    assert result.ok and result.profile == README_PROFILE


@pytest.mark.parametrize(
    ("frames", "problem"),
    [
        ([], "no valid frames"),
        (_frames([FireplaceState(light=1, fan=1), FireplaceState(light=2, fan=2)]), "only 2 frames"),
        (_frames([FireplaceState()] * 5), "distinct cmd1"),
    ],
)
def test_learn_gates_reject(frames, problem):
    result = learn_profile(frames, Thresholds())
    assert not result.ok and any(problem in p for p in result.problems)


def test_learn_rejects_inconsistent_constants():
    a = _frames([FireplaceState(), FireplaceState(power=True, flame=1)])
    b = _frames([FireplaceState(power=True, flame=3, light=2)], RemoteProfile(0x257A02, 1, 2, 3, 4))
    result = learn_profile(a + b, Thresholds())
    assert not result.ok and any("inconsistent" in p for p in result.problems)


def test_learn_reports_other_serials():
    mine = _frames([FireplaceState(), FireplaceState(power=True, flame=1), FireplaceState(light=2, flame=4)])
    other = _frames([FireplaceState()], RemoteProfile(0x123456, 1, 2, 3, 4))
    result = learn_profile(mine + other, Thresholds())
    assert result.ok and result.other_serials == {"123456": 1}


@pytest.mark.parametrize(
    ("factory", "error"),
    [
        (lambda: FireplaceState(power="false"), TypeError),
        (lambda: FireplaceState(light=7), ValueError),
        (lambda: FireplaceState(flame=True), TypeError),
        (lambda: RemoteProfile(1 << 24, 0, 0, 0, 0), ValueError),
        (lambda: RemoteProfile(1, 16, 0, 0, 0), ValueError),
        (lambda: Features(fan="false"), TypeError),
        (lambda: Frame(0, 0x1FF, 0, 0, 0), ValueError),
        (lambda: Frame(1 << 24, 0, 0, 0, 0), ValueError),
        (lambda: word_symbols(256, 0), ValueError),
    ],
)
def test_construction_is_strict(factory, error):
    with pytest.raises(error):
        factory()


@pytest.mark.parametrize(
    "state",
    [
        FireplaceState(light=1),
        FireplaceState(fan=1),
        FireplaceState(front=True),
        FireplaceState(aux=True),
        FireplaceState(cpi=True),
    ],
)
def test_absent_features_must_stay_off(state):
    none = Features(light=False, fan=False, front=False, aux=False, cpi=False)
    with pytest.raises(CommandRejectedError):
        validate_transmit(state, none)


def test_thermostat_never_transmittable():
    with pytest.raises(CommandRejectedError):
        validate_transmit(FireplaceState(thermostat=True), Features(), allow_on_with_flame_zero=True)


def test_flame_zero_rules():
    features = Features()
    validate_transmit(FireplaceState(power=False, flame=3), features)  # native remotes keep flame when OFF
    with pytest.raises(CommandRejectedError):
        validate_transmit(FireplaceState(power=True), features)
    validate_transmit(FireplaceState(power=True), features, allow_on_with_flame_zero=True)


def test_encode_for_transmit_validates_then_encodes():
    assert (
        encode_for_transmit(FireplaceState(power=True, flame=1), README_PROFILE, Features()).hex() == "257a020101f126"
    )
    with pytest.raises(CommandRejectedError):
        encode_for_transmit(FireplaceState(thermostat=True), README_PROFILE, Features())


def test_profile_round_trip_strict_parsing_and_redaction():
    assert RemoteProfile.from_dict(README_PROFILE.to_dict()) == README_PROFILE
    for bad in (
        README_PROFILE.to_dict() | {"extra": "1"},
        README_PROFILE.to_dict() | {"serial": "257a02"},
        README_PROFILE.to_dict() | {"serial": "0x257A02"},
        {k: v for k, v in README_PROFILE.to_dict().items() if k != "variant"},
    ):
        with pytest.raises(ValueError):
            RemoteProfile.from_dict(bad)
    assert "257A02" not in repr(README_PROFILE) and "257A02" not in README_PROFILE.redacted()
    assert "257a02" not in repr(Frame.encode(README_STATE, README_PROFILE)).lower()


def test_learning_confidence_thresholds_are_injected():
    frames = _frames([FireplaceState(), FireplaceState(light=2, flame=4)])
    assert not learn_profile(frames, Thresholds()).ok
    strict = learn_profile(frames, Thresholds(learn_min_frames=4))
    assert "only 2 frames (need 4)" in strict.problems
    frames += _frames([FireplaceState(light=3, flame=5)])
    assert learn_profile(frames, Thresholds()).ok
    assert not learn_profile(frames, Thresholds(learn_min_frames=4)).ok

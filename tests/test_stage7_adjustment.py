# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the fresh-baseline and single-burst guarantees on the simulated radio."""

import signal
import sys
from dataclasses import replace
from io import StringIO
from itertools import pairwise

import pytest

from smartfire.bringup import cli, command, stages
from smartfire.bringup.report import Level, StageResult, Verdict
from smartfire.bringup.rig import SimRig
from smartfire.bringup.stages import stage7_adjustment
from smartfire.cc1101.driver import CC1101, RxReport
from smartfire.cc1101.registers import Strobe
from smartfire.config import Config, RadioConfig, SafetyLimits
from smartfire.proflame2.codec import Frame, burst_chips, bytes_to_bits, chips_to_bytes, ecc_byte
from smartfire.proflame2.decoder import find_frames
from smartfire.proflame2.layout import CHIP_RATE_BPS
from smartfire.proflame2.state import Features, FireplaceState
from smartfire.radio.proflame_radio import ProflameRadio, decode_sample_bursts
from smartfire.simulation.scenario import SIM_REMOTE
from smartfire.store import LearnedRecord, load_record, save_record

BASELINE = FireplaceState(power=True, flame=4, light=2, fan=3, front=True, aux=True, cpi=True)
OTHER_REMOTE = replace(SIM_REMOTE, serial=SIM_REMOTE.serial + 1)
STEPS = [
    ("light-up", "light", 3),
    ("light-down", "light", 1),
    ("fan-up", "fan", 4),
    ("fan-down", "fan", 2),
    ("flame-down", "flame", 3),
]


@pytest.fixture
def session(tmp_path, monkeypatch, operator_terminal):
    rig = SimRig(Config(radio=RadioConfig(frequency_hz=315_060_000), features=Features(front=True, aux=True)))
    path = tmp_path / "profile.json"
    save_record(LearnedRecord(SIM_REMOTE, FireplaceState(light=5), copies=5, gap_chips=22), path)
    keys = []
    strobe = rig.chip._strobe

    def track(instruction):
        if instruction == Strobe.STX:
            keys.append(len(rig.chip.transmitted))
        strobe(instruction)

    monkeypatch.setattr(rig.chip, "_strobe", track)
    return rig, path, keys


def schedule(monkeypatch, rig, *parts, delay=0.2):
    """Queue one or more frames when the baseline instruction is displayed."""
    chips = [0] * int(delay * CHIP_RATE_BPS)
    for part in parts:
        if isinstance(part, Frame):
            chips.extend(burst_chips(part, copies=1, gap_chips=22))
        else:
            chips.extend([0] * int(part * CHIP_RATE_BPS))

    def announce(key, text):
        assert key == "adjust_baseline" and "ONE LIGHT change" in text and "30 s" in text
        data = chips_to_bytes([chip for chip in chips for _ in range(rig.cfg.radio.rx_oversample)])
        rig.chip.schedule_rx(data)
        return True

    monkeypatch.setattr(rig, "announce", announce)


def run(session, step="light-up", *, transmit=True):
    rig, path, _ = session
    return stages.stage_command(rig, step=step, transmit=transmit, profile_path=path)


def sent_states(session):
    rig, _, keys = session
    air = bytes(rig.chip.transmitted)
    states = []
    for start, end in pairwise([*keys, len(air)]):
        frames = find_frames(bytes_to_bits(air[start:end]))
        assert len(frames) == 5 and all(decoded.frame.ecc_matches(SIM_REMOTE) for decoded in frames)
        state = frames[0].frame.state()
        assert all(decoded.frame.state() == state for decoded in frames)
        states.append(state)
    return states


def assert_no_send(session):
    rig, path, keys = session
    assert not keys and not rig.chip.transmitted
    if path.exists():
        assert load_record(path).last_state == FireplaceState(light=5)


@pytest.mark.parametrize(("step", "field", "level"), STEPS)
def test_adjustment_preserves_all_other_fields_and_sends_one_burst(session, monkeypatch, step, field, level):
    rig, path, _ = session
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    target = replace(BASELINE, **{field: level})
    prompt = rig.prompt

    def inspect_prompt(key, text, *args, **kwargs):
        if key == "adjust_confirm":
            assert BASELINE.describe() in text and target.describe() in text
            assert "-10 dBm" in text and "315.060 MHz" in text and "5 copies, 22-chip gaps" in text
            assert "Operator present? CO alarm present?" in text
            assert not rig.chip.transmitted
        if key == "adjust_beep":
            assert load_record(path).last_state == target  # saved before operator feedback
            assert text == "Did the receiver beep? [y/n]: "
        if key == "adjust_effect":
            assert text == f"Did the {field} change one level {step.rsplit('-', 1)[1]}? [y/n/? (can't tell)/off]: "
        return prompt(key, text, *args, **kwargs)

    monkeypatch.setattr(rig, "prompt", inspect_prompt)
    result = run(session, step)
    assert result.ok, result.render()
    assert rig.prompts == ["adjust_confirm", "adjust_beep", "adjust_effect"]
    assert sent_states(session) == [target]
    assert load_record(path).last_state_source == "commanded"
    assert f"The OEM remote still shows {field} {getattr(BASELINE, field)}" in result.render()


@pytest.mark.parametrize(
    ("step", "changes", "reason"),
    [
        ("light-up", {"power": False}, "power OFF"),
        ("light-up", {"thermostat": True}, "thermostat/SMART"),
        ("light-up", {"flame": 0}, "power ON with flame 0"),
        ("flame-down", {"flame": 1}, "at least 2"),
        ("light-up", {"light": 6}, "light cannot change"),
        ("light-down", {"light": 0}, "light cannot change"),
        ("fan-up", {"fan": 6}, "fan cannot change"),
        ("fan-down", {"fan": 0}, "fan cannot change"),
    ],
)
def test_unsafe_baseline_is_refused(session, monkeypatch, step, changes, reason):
    schedule(monkeypatch, session[0], Frame.encode(replace(BASELINE, **changes), SIM_REMOTE))
    result = run(session, step)
    assert result.failed("baseline") and reason in result.render()
    assert_no_send(session)


@pytest.mark.parametrize(("step", "field"), [("light-down", "light"), ("fan-down", "fan")])
def test_refuses_absent_feature_even_if_step_would_set_it_to_zero(session, monkeypatch, step, field):
    rig, _, _ = session
    rig.cfg = replace(rig.cfg, features=replace(rig.cfg.features, **{field: False}))
    schedule(monkeypatch, rig, Frame.encode(replace(BASELINE, **{field: 1}), SIM_REMOTE))
    result = run(session, step)
    assert result.failed("baseline") and f"no {field} function" in result.render()
    assert_no_send(session)


@pytest.mark.parametrize("gate", ["transmit", "TTY", "profile"])
def test_requires_transmit_terminal_and_profile(session, monkeypatch, gate):
    rig, path, _ = session
    if gate == "TTY":
        monkeypatch.setattr(sys, "stdin", StringIO())
    if gate == "profile":
        path.unlink()
    result = run(session, transmit=gate != "transmit")
    assert result.verdict is Verdict.FAIL and gate in result.render()
    assert not rig.prompts
    assert_no_send(session)


@pytest.mark.parametrize("heard", [None, OTHER_REMOTE, replace(SIM_REMOTE, c1=0)])
def test_requires_profile_matched_frame(session, monkeypatch, heard):
    parts = () if heard is None else (Frame.encode(BASELINE, heard),)
    schedule(monkeypatch, session[0], *parts)
    result = run(session)
    assert result.failed("baseline") and "no matching OEM remote frame" in result.render()
    assert_no_send(session)


def test_ignores_foreign_events_and_uses_last_matching_frame(session, monkeypatch):
    rig, _, _ = session
    foreign = Frame.encode(replace(BASELINE, power=False), OTHER_REMOTE)
    latest = replace(BASELINE, flame=2, light=4)
    schedule(
        monkeypatch, rig, foreign, 0.5, Frame.encode(BASELINE, SIM_REMOTE), Frame.encode(latest, SIM_REMOTE), foreign
    )
    result = run(session, "flame-down")
    assert result.ok, result.render()
    assert sent_states(session) == [replace(latest, flame=1)]


def test_invalid_latest_matching_frame_does_not_fall_back(session, monkeypatch):
    valid = Frame.encode(BASELINE, SIM_REMOTE)
    cmd2 = valid.cmd2 | 7  # unsupported flame level
    invalid = replace(valid, cmd2=cmd2, err2=ecc_byte(cmd2, SIM_REMOTE.c2, SIM_REMOTE.d2))
    schedule(monkeypatch, session[0], valid, invalid)
    result = run(session)
    assert result.failed("baseline") and "flame must be 0..6" in result.render()
    assert_no_send(session)


@pytest.mark.parametrize(("overflows", "has_gap"), [(1, True), (1, False), (0, True)])
def test_rx_loss_can_hide_a_later_off_frame(session, monkeypatch, overflows, has_gap):
    rig, _, _ = session
    oversample = rig.cfg.radio.rx_oversample
    off = replace(BASELINE, power=False)

    def received_bytes(state):
        chips = burst_chips(Frame.encode(state, SIM_REMOTE), copies=1, gap_chips=22)
        return chips_to_bytes([chip for chip in chips for _ in range(oversample)])

    on_bytes, off_bytes = received_bytes(BASELINE), received_bytes(off)
    truncated = bytearray(on_bytes + off_bytes[: len(off_bytes) // 2])
    report = RxReport(data=truncated, overflows=overflows, gap_offsets=[len(truncated)] if has_gap else [])
    for capture, expected in ((RxReport(data=bytearray(on_bytes + off_bytes)), [BASELINE, off]), (report, [BASELINE])):
        bursts, _ = decode_sample_bursts(capture, oversample)
        assert [decoded.frame.state() for burst in bursts for decoded in burst] == expected

    monkeypatch.setattr(ProflameRadio, "listen_for_transmission", lambda *args, **kwargs: report)
    result = run(session)
    assert result.failed("baseline") and "receive data lost during the baseline; repeat" in result.render()
    assert "adjust_confirm" not in rig.prompts
    assert_no_send(session)


@pytest.mark.parametrize("answer", ["", "y", "yes", "YES ", " YES", "YES please"])
def test_requires_exact_yes(session, monkeypatch, answer):
    rig, _, _ = session
    rig.answers["adjust_confirm"] = answer
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    assert run(session).verdict is Verdict.NOT_RUN
    assert_no_send(session)


@pytest.mark.parametrize("when", ["confirmation", "calibration"])
def test_baseline_age_is_checked_before_keying(session, monkeypatch, when):
    rig, _, _ = session
    rig.cfg = replace(rig.cfg, safety=SafetyLimits(baseline_max_age_s=10))
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    prompt, calibrate = rig.prompt, CC1101.calibrate

    def slow_prompt(key, *args, **kwargs):
        answer = prompt(key, *args, **kwargs)
        if key == "adjust_confirm" and when == "confirmation":
            rig.sleep(11)
        return answer

    def slow_calibrate(chip, *args, **kwargs):
        if when == "calibration":
            rig.sleep(11)
        return calibrate(chip, *args, **kwargs)

    monkeypatch.setattr(rig, "prompt", slow_prompt)
    monkeypatch.setattr(CC1101, "calibrate", slow_calibrate)
    result = run(session)
    assert result.verdict is Verdict.FAIL and "baseline too old; repeat" in result.render()
    assert_no_send(session)


@pytest.mark.parametrize("inside_reserve", [False, True], ids=["expired", "inside-tx-reserve"])
def test_baseline_age_is_checked_at_strobe(session, monkeypatch, inside_reserve):
    rig, _, _ = session
    rig.cfg = replace(rig.cfg, safety=SafetyLimits(baseline_max_age_s=10))
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    prompt, strobe = rig.prompt, CC1101.strobe
    deadline = None

    def observe_deadline(key, *args, **kwargs):
        nonlocal deadline
        if key == "adjust_confirm":
            deadline = kwargs["deadline"]
        return prompt(key, *args, **kwargs)

    def pause(chip, instruction, **kwargs):
        if instruction is Strobe.STX:
            assert deadline is not None
            reserve = rig.cfg.timing.state_timeout_s
            assert rig.clock() + reserve < deadline  # The earlier check could pass.
            strobe_at = deadline - reserve / 2 if inside_reserve else deadline + 0.01
            rig.sleep(strobe_at - rig.clock())
        return strobe(chip, instruction, **kwargs)

    monkeypatch.setattr(rig, "prompt", observe_deadline)
    monkeypatch.setattr(CC1101, "strobe", pause)
    result = run(session)
    assert result.failed("tx") and "baseline too old; repeat" in result.render()
    assert "possible ON" not in result.render() and not rig.chip.tx_fifo
    assert_no_send(session)


def test_baseline_ages_between_reception_and_confirmation_prompt(session, monkeypatch):
    rig, _, _ = session
    rig.cfg = replace(rig.cfg, safety=SafetyLimits(baseline_max_age_s=10))
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    validate, prompt = stage7_adjustment.validate_transmit, rig.prompt

    def slow_validation(*args):
        rig.sleep(6)
        validate(*args)

    def slow_prompt(key, *args, **kwargs):
        answer = prompt(key, *args, **kwargs)
        if key == "adjust_confirm":
            assert answer == "YES"
            rig.sleep(5)
        return answer

    monkeypatch.setattr(stage7_adjustment, "validate_transmit", slow_validation)
    monkeypatch.setattr(rig, "prompt", slow_prompt)
    result = run(session)
    assert result.failed("baseline") and "baseline too old; repeat" in result.render()
    assert_no_send(session)


def test_late_frame_is_aged_from_reception_not_the_start_of_listening(session, monkeypatch):
    rig, _, _ = session
    rig.cfg = replace(rig.cfg, safety=SafetyLimits(baseline_max_age_s=10))
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE), delay=25)
    result = run(session)
    assert result.ok, result.render()
    assert sent_states(session) == [replace(BASELINE, light=3)]


def test_off_response_reuses_off_retry_and_confirmation(session, monkeypatch):
    rig, path, _ = session
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    rig.answers["adjust_effect"] = "off"
    prompt, off_answers = rig.prompt, iter(["n", "OFF"])

    def answer(key, *args, **kwargs):
        if key == "off_confirm":
            return next(off_answers)
        return prompt(key, *args, **kwargs)

    monkeypatch.setattr(rig, "prompt", answer)
    result = run(session)
    assert not result.ok and "operator confirmed the fire is OFF" in result.render()
    assert "Set the OEM remote to OFF" in result.render()
    target = replace(BASELINE, light=3)
    off = replace(target, power=False)
    assert sent_states(session) == [target, off, off] and load_record(path).last_state == off


@pytest.mark.parametrize("when", ["adjust_confirm", "adjust_beep", "off_confirm"])
@pytest.mark.parametrize("interrupt", ["keyboard", "signal"])
def test_abort_has_no_automatic_send(session, monkeypatch, when, interrupt):
    rig, _, _ = session
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    rig.answers["adjust_effect"] = "off"
    prompt = rig.prompt

    def abort(key, *args, **kwargs):
        if key == when:
            if interrupt == "keyboard":
                raise KeyboardInterrupt
            signal.raise_signal(signal.SIGTERM)
            return "YES" if key == "adjust_confirm" else "n"
        return prompt(key, *args, **kwargs)

    monkeypatch.setattr(rig, "prompt", abort)
    result = run(session, "flame-down")
    report = result.render()
    assert not result.ok and "interrupted" in report
    if when == "adjust_confirm":
        assert "nothing transmitted" in report
        assert_no_send(session)
    else:
        target = replace(BASELINE, flame=3)
        assert sent_states(session) == ([target] if when == "adjust_beep" else [target, replace(target, power=False)])
        assert "possible ON at flame 3" in report and "use the OEM remote" in report


@pytest.mark.parametrize("when", ["calibration", "before_strobe", "after_strobe"])
def test_signal_before_or_during_transmit(session, monkeypatch, when):
    rig, path, _ = session
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    calibrate, strobe, chip_strobe = CC1101.calibrate, CC1101.strobe, rig.chip._strobe

    def signal_calibrate(chip, *args, **kwargs):
        if when == "calibration":
            signal.raise_signal(signal.SIGINT)
        return calibrate(chip, *args, **kwargs)

    def signal_before_strobe(chip, instruction, **kwargs):
        if instruction is Strobe.STX and when == "before_strobe":
            signal.raise_signal(signal.SIGINT)
        return strobe(chip, instruction, **kwargs)

    def signal_after_strobe(instruction):
        chip_strobe(instruction)
        if instruction == Strobe.STX and when == "after_strobe":
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(CC1101, "calibrate", signal_calibrate)
    monkeypatch.setattr(CC1101, "strobe", signal_before_strobe)
    monkeypatch.setattr(rig.chip, "_strobe", signal_after_strobe)
    result = run(session)
    assert not result.ok and "interrupted (SIGINT)" in result.render()
    if when != "after_strobe":
        assert "nothing transmitted" in result.render() and "possible ON" not in result.render()
        assert_no_send(session)
    else:
        target = replace(BASELINE, light=3)
        assert sent_states(session) == [target]
        assert "possible ON at flame 4" in result.render()
        assert load_record(path).last_state == target
    assert "adjust_beep" not in rig.prompts


def test_signal_before_requested_off_strobe_stops_further_sends(session, monkeypatch):
    rig, _, keys = session
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    rig.answers["adjust_effect"] = "off"
    strobe = CC1101.strobe

    def signal_before_off(chip, instruction, **kwargs):
        if instruction is Strobe.STX and keys:
            signal.raise_signal(signal.SIGINT)
        return strobe(chip, instruction, **kwargs)

    monkeypatch.setattr(CC1101, "strobe", signal_before_off)
    result = run(session)
    assert result.failed("interrupted") and "possible ON at flame 4" in result.render()
    assert sent_states(session) == [replace(BASELINE, light=3)] and "off_confirm" not in rig.prompts


def test_signal_after_both_confirmations_cannot_report_pass(session, monkeypatch):
    schedule(monkeypatch, session[0], Frame.encode(BASELINE, SIM_REMOTE))
    add = StageResult.add

    def interrupt_at_end(result, name, *args, **kwargs):
        if name == "coexistence":
            signal.raise_signal(signal.SIGTERM)
        return add(result, name, *args, **kwargs)

    monkeypatch.setattr(StageResult, "add", interrupt_at_end)
    result = run(session)
    assert result.failed("interrupted") and "possible ON at flame 4" in result.render()
    assert sent_states(session) == [replace(BASELINE, light=3)]


@pytest.mark.parametrize(("fault", "check"), [("no_xtal", "radio"), ("no_lock", "tx")])
def test_radio_fault_fails_without_retry(session, monkeypatch, fault, check):
    rig, _, _ = session
    rig.chip.faults.add(fault)
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    result = run(session)
    assert result.failed(check), result.render()
    assert_no_send(session)


def test_failed_save_is_reported_without_another_burst(session, monkeypatch):
    schedule(monkeypatch, session[0], Frame.encode(BASELINE, SIM_REMOTE))

    def disk_full(*args):
        raise OSError("disk full")

    monkeypatch.setattr(command, "save_record", disk_full)
    result = run(session)
    assert "could not save the last known state" in result.render()
    assert sent_states(session) == [replace(BASELINE, light=3)]


@pytest.mark.parametrize(
    "answers", [{"adjust_beep": "n"}, {"adjust_effect": "n"}, {"adjust_beep": "n", "adjust_effect": "?"}]
)
def test_missing_confirmation_prints_decision_tree(session, monkeypatch, answers):
    rig, _, _ = session
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    rig.answers.update(answers)
    result = run(session)
    assert result.verdict is Verdict.FAIL
    assert all(hint in result.render() for hint in ("--power 0", "closer", "REMOTE", "batteries"))
    assert sent_states(session) == [replace(BASELINE, light=3)]


def test_can_pass_on_beep_when_the_operator_cannot_see_the_effect(session, monkeypatch):
    rig, _, _ = session
    schedule(monkeypatch, rig, Frame.encode(BASELINE, SIM_REMOTE))
    rig.answers["adjust_effect"] = "?"
    result = run(session)
    effect = next(check for check in result.checks if check.name == "effect")
    assert result.verdict is Verdict.PASS and effect.level is Level.WARN
    assert effect.message == "beep confirmed the state change; effect not seen"
    assert sent_states(session) == [replace(BASELINE, light=3)]


@pytest.mark.parametrize("step", [case[0] for case in STEPS])
def test_cli_parses_and_runs_the_adjustment(session, step, capsys):
    _, path, _ = session
    assert cli.main(["diag", "command", "--sim", "--transmit", "--step", step, "--profile", str(path)]) == cli.EXIT_PASS
    assert f"Single adjustment ({step})" in capsys.readouterr().out

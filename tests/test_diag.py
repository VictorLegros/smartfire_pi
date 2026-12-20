# SPDX-License-Identifier: GPL-3.0-or-later
"""The diagnostics must tell faults apart (requirements B2/B5), and the transmit stages must fail toward
OFF (project safety rules). Each simulated fault maps to one expected failing check and cause."""

import json
import os
import signal
import stat
import subprocess
import sys
from dataclasses import replace

import pytest

from smartfire.bringup import cli, command, stages
from smartfire.bringup import monitor as monitor_module
from smartfire.bringup.constants import ALT_FUNCTION_LINES, OFF_ATTEMPTS, OFF_CONFIRM_TIMEOUT_S, SCAN_LINES
from smartfire.bringup.monitor import BurstMonitor
from smartfire.bringup.report import Level, Verdict, save_run
from smartfire.bringup.rig import HardwareRig, RadioInUseError, SimRig
from smartfire.bringup.signals import OperatorAbortError
from smartfire.cc1101.driver import CC1101
from smartfire.cc1101.registers import Strobe
from smartfire.config import SPI0_LINES, Config, RadioConfig, Timing
from smartfire.proflame2.codec import Frame, burst_chips, bytes_to_bits, chips_to_bytes, frame_chips
from smartfire.proflame2.decoder import find_frames, samples_to_chips
from smartfire.proflame2.layout import CHIP_RATE_BPS
from smartfire.proflame2.state import FireplaceState
from smartfire.radio.proflame_radio import ProflameRadio, RxReport, decode_capture
from smartfire.simulation.scenario import SIM_PEAK_HZ, SIM_REMOTE
from smartfire.store import LearnedRecord, load_record, save_record


def rig(*faults, **answers):
    return SimRig(Config(), set(faults), answers=answers)


def failing(result):
    return [c for c in result.checks if c.level is Level.FAIL]


def last_sent_state(r):
    frames = find_frames(samples_to_chips(bytes_to_bits(bytes(r.chip.transmitted)), 1))
    return frames[-1].frame.state() if frames else None


@pytest.fixture
def learned(tmp_path, operator_terminal):
    """A rig that has completed the learn stage, and its profile path."""
    path = tmp_path / "profile.json"
    r = rig()
    assert stages.stage_learn(r, seconds=20, profile_path=path).ok
    r.chip.transmitted.clear()
    return r, path


# --- Platform, spi, gdo and configure --------------------------------------------------------------------
def test_healthy_ladder_passes_and_saves_canonical_stage_names(tmp_path):
    r = rig()
    for stage in (stages.stage_platform, stages.stage_spi, stages.stage_gdo, stages.stage_configure):
        result = stage(r)
        assert result.ok, result.render()
        path = save_run(result, tmp_path)
        assert json.loads(path.read_text())["stage"] == result.stage


@pytest.mark.parametrize(
    ("flags", "level"), [(0, Level.PASS), (0x10001, Level.FAIL), *((1 << bit, Level.WARN) for bit in range(16, 20))]
)
def test_platform_decodes_current_and_historical_power_flags(monkeypatch, flags, level):
    monkeypatch.setattr("shutil.which", lambda command: command)
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, f"throttled={flags:#x}")
    )
    report = stages.stage_platform(HardwareRig(Config()))
    assert next(check.level for check in report.checks if check.name == "power") is level


def test_platform_power_check_timeout_is_a_diagnosed_failure(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda command: command)

    def time_out(command, *, timeout, **kwargs):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(subprocess, "run", time_out)
    report = stages.stage_platform(HardwareRig(Config()))
    assert report.failed("power")
    assert "timed out" in report.render() and "check system load" in report.render()


@pytest.mark.parametrize(
    ("fault", "check", "phrase"),
    [
        ("absent", "status", "unpowered"),
        ("miso_open", "status", "SPI lines"),
        ("miso_low", "status", "SPI lines"),
        ("mosi_low", "identity", "SI (MOSI) open or stuck low"),
        ("mosi_high", "status", "SI (MOSI) floating high"),
        ("no_xtal", "status", "crystal"),
        ("ce_wrong", "chip_select", "pin 26"),
    ],
)
def test_spi_fault_classification(fault, check, phrase):
    result = stages.stage_spi(rig(fault))
    assert result.verdict is Verdict.FAIL
    assert any(c.name == check and phrase in c.cause for c in failing(result)), result.render()


def test_spi_classifies_an_undriven_miso_the_same_whether_it_floats_low_or_high():
    for level in (0x00, 0xFF):
        r = rig("miso_open")
        r.chip.undriven_miso = level
        result = stages.stage_spi(r)
        assert any("SPI lines" in c.cause for c in failing(result)), result.render()


def test_spi_signal_integrity_is_a_warning_with_low_clock_working():
    result = stages.stage_spi(rig("noisy_fast"))
    assert result.ok and any(c.name == "fast" and c.level is Level.WARN for c in result.checks)


@pytest.mark.parametrize(
    ("fault", "phrase"),
    [("gdo0_open", "never follows"), ("gdo_swapped", "swapped"), ("gdo0_on_gpio23", "GPIO23 (pin 16)")],
)
def test_gdo_fault_classification(fault, phrase):
    result = stages.stage_gdo(rig(fault))
    assert any(c.name == "gdo0" and phrase in c.message for c in failing(result)), result.render()


def test_gdo_scan_never_touches_alternate_function_pins():
    assert not set(SCAN_LINES) & (ALT_FUNCTION_LINES | SPI0_LINES)


def test_configure_detects_lock_failure():
    assert stages.stage_configure(rig("no_lock")).failed("calibrate")


@pytest.mark.parametrize(("stage", "fault"), [(stages.stage_gdo, "no_xtal"), (stages.stage_configure, "absent")])
def test_radio_errors_become_fails_not_tracebacks(stage, fault):
    result = stage(rig(fault))
    assert result.verdict is Verdict.FAIL and failing(result)


# --- Listen and learn ------------------------------------------------------------------------------------------
def test_listen_hears_remote_and_narrow_sweep_finds_carrier():
    session = SimRig(Config(radio=RadioConfig(frequency_hz=SIM_PEAK_HZ)))
    result = stages.stage_listen(session, seconds=4, sweep=True, dwell_s=1.0)
    assert result.ok, result.render()
    sweep = next(c for c in result.checks if c.name == "sweep")
    assert abs(sweep.evidence["best_hz"] - SIM_PEAK_HZ) <= 25_000
    assert len(sweep.evidence["table"]) == 7
    assert [check.name for check in result.checks].count("sweep_step") == 7


@pytest.mark.parametrize(("seconds", "bursts"), [(1, 1), (2, 2)])
def test_listen_warns_and_withholds_pass_for_few_bursts(seconds, bursts):
    result = stages.stage_listen(rig(), seconds=seconds)
    rise = next(check for check in result.checks if check.name == "rise")
    assert result.verdict is Verdict.NOT_RUN
    assert rise.level is Level.WARN and rise.evidence["bursts_decoded"] == bursts
    assert "few bursts decoded" in rise.message and "run the learn stage" in rise.next_step


def test_listen_energy_without_proflame_frames_fails():
    r = rig()

    def prompt(key, *args):
        if key == "press_buttons":
            r.chip.schedule_rx(bytes([0xF0, 0x0F]) * 20_000)  # another 315 MHz device
        return ""

    r.prompt = prompt
    result = stages.stage_listen(r, seconds=4)
    assert result.failed("rise") and "no Proflame frames" in failing(result)[0].message


def test_learn_learns_and_saves_privately(learned):
    _, path = learned
    record = load_record(path)
    assert record.profile == SIM_REMOTE and record.copies == 5 and record.gap_chips == 12
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert not list(path.parent.glob(".profile-*.tmp"))


@pytest.mark.parametrize(("stage", "seconds"), [("listen", 20), ("learn", 120)])
def test_listen_defaults_and_modal_remote_instructions(monkeypatch, tmp_path, stage, seconds):
    session = rig()
    real_prompt = session.prompt
    prompts = []

    def prompt(key, text, *args, **kwargs):
        prompts.append(text)
        return real_prompt(key, text, *args, **kwargs)

    monkeypatch.setattr(session, "prompt", prompt)
    result = (
        stages.stage_listen(session)
        if stage == "listen"
        else stages.stage_learn(session, profile_path=tmp_path / "p.json")
    )
    assert result.ok, result.render()
    assert f"Listen for {seconds} s" in prompts[0]
    if stage == "listen":
        assert "Select LIGHT with the mode button: press up, wait for the beep, press down, wait." in prompts[0]
        assert "Then select FAN and do the same. Repeat once. Don't use FLAME." in prompts[0]
        assert "~every 5 s" in prompts[0]
    else:
        assert "With the fire ON: select LIGHT, press up, wait for the beep, press down, wait" in prompts[0]
        assert "select FAN and do the same; repeat once; finish with OFF as the last press" in prompts[0]
        assert "the saved baseline is the last frame, and the replay stage needs OFF" in prompts[0]


@pytest.mark.parametrize("transmission", [False, True])
def test_learn_distinguishes_silence_from_a_weak_transmission(tmp_path, monkeypatch, transmission):
    rssi = [(0.0, -105.0), (0.02, -105.0), (0.04, -86.0 if transmission else -105.0)]
    monkeypatch.setattr(ProflameRadio, "capture", lambda *args: RxReport(data=bytearray(100), rssi=rssi))
    result = stages.stage_learn(rig(), profile_path=tmp_path / "profile.json")
    check = next(check for check in result.checks if check.name == "learn")
    assert check.level is Level.FAIL
    if transmission:
        assert "transmissions seen but no frames decoded" in check.cause
        assert check.next_step == "go back to the listen stage"
    else:
        assert check.message == "no transmissions seen: press the remote during the listening window"
        assert not check.next_step


def noisy_native_capture(*, copies=5, missing=(0,), gaps=(22, 22, 22), with_rssi=True, rssi_tail_loss_s=0, pause_s=0.5):
    # Each burst begins on a slightly fast sample clock and the slicer chatters in the low gaps.
    # RSSI still sees the complete transmission, including the first copy lost during settling.
    oversample = 8
    sample_rate = CHIP_RATE_BPS * oversample
    samples_per_chip = oversample * 1.002
    pause = [0] * round(sample_rate * pause_s)
    samples = pause.copy()
    windows = []
    for index, gap in enumerate(gaps):
        state = FireplaceState(flame=6, light=index % 2, fan=(index + 1) // 2)
        chips = frame_chips(Frame.encode(state, SIM_REMOTE))
        frame_samples = [
            chip
            for i, chip in enumerate(chips)
            for _ in range(round((i + 1) * samples_per_chip) - round(i * samples_per_chip))
        ]
        period = (len(chips) + gap) * samples_per_chip
        start = len(samples)
        for copy in range(copies):
            samples += [0] * len(frame_samples) if copy in missing else frame_samples
            gap_samples = start + round((copy + 1) * period) - len(samples)
            samples += [int(i % 4 >= 2) for i in range(gap_samples - 1)] + [0]
        windows.append((start / sample_rate, len(samples) / sample_rate - rssi_tail_loss_s))
        samples += pause

    rssi = []
    if with_rssi:
        for tick in range(len(samples) * 50 // sample_rate):
            timestamp = tick / 50
            hot = any(start <= timestamp < end for start, end in windows)
            rssi.append((timestamp, -48.0 if hot else -95.5))
    return RxReport(data=bytearray(chips_to_bytes(samples)), duration_s=len(samples) / sample_rate, rssi=rssi)


def test_learn_captures_native_timing_through_chatter_and_replay_uses_it(tmp_path, monkeypatch, operator_terminal):
    r, path = SimRig(Config(radio=RadioConfig(rx_oversample=8))), tmp_path / "profile.json"
    capture = noisy_native_capture()
    chip_bursts, _ = decode_capture(capture, 8)
    assert max(map(len, chip_bursts)) == 1  # Quantized chatter breaks chip-domain grouping.
    monkeypatch.setattr(ProflameRadio, "capture", lambda *args: capture)
    result = stages.stage_learn(r, profile_path=path)
    assert result.ok, result.render()
    assert "3 transmissions seen, 3 decoded" in result.render()
    timing = next(check.evidence for check in result.checks if check.name == "timing")
    assert timing["observed_copies"] == [4, 4, 4]
    assert timing["inferred_copies"] == timing["rssi_copies"] == 5
    assert timing["spacing_chips"] == pytest.approx(204.4, abs=0.5)
    assert timing["spacing_ms"] == pytest.approx(85.2, abs=0.25)
    assert timing["gap_chips"] == 22
    coverage = next(check.evidence for check in result.checks if check.name == "coverage")
    assert coverage["varied"] == ["light", "fan"]
    assert coverage["fixed"] == {
        "power": "OFF",
        "flame": 6,
        "front": "off",
        "aux": "off",
        "pilot": "IPI",
        "thermostat": "off",
    }
    record = load_record(path)
    assert (record.copies, record.gap_chips) == (5, 22)
    result = stages.stage_replay(r, transmit=True, profile_path=path)
    assert result.ok, result.render()
    assert "TX burst timing: 5 copies, 22-chip gaps" in result.render()
    frames = find_frames(bytes_to_bits(bytes(r.chip.transmitted)))
    assert [frame.start_chip for frame in frames] == [0, 204, 408, 612, 816]


@pytest.mark.parametrize("other_remote_frames", [False, True])
def test_learn_excludes_foreign_rssi_windows(tmp_path, monkeypatch, other_remote_frames):
    session = SimRig(Config(radio=RadioConfig(rx_oversample=8)))
    path = tmp_path / "profile.json"
    capture = noisy_native_capture(missing=())
    foreign_data = b""
    if other_remote_frames:
        other_remote = replace(SIM_REMOTE, serial=0x123456)
        frame = Frame.encode(FireplaceState(), other_remote)
        foreign_data = chips_to_bytes([chip for chip in frame_chips(frame) for _ in range(8)])
    for _ in range(4):
        start = len(capture.data) / CHIP_RATE_BPS  # Eight samples per chip, one packed byte per chip.
        capture.data.extend(foreign_data.ljust(2 * CHIP_RATE_BPS, b"\0"))
        capture.rssi.extend((start + tick / 50, -48.0 if tick < 35 else -95.5) for tick in range(100))
    capture.duration_s = len(capture.data) / CHIP_RATE_BPS
    monkeypatch.setattr(ProflameRadio, "capture", lambda *args: capture)

    result = stages.stage_learn(session, profile_path=path)
    assert result.ok, result.render()
    assert f"7 transmissions seen, {7 if other_remote_frames else 3} decoded" in result.render()
    timing = next(check.evidence for check in result.checks if check.name == "timing")
    assert timing["observed_copies"] == [5] * 3
    assert timing["inferred_copies"] == timing["rssi_copies"] == 5
    assert not any(check.name == "copy_inference" for check in result.checks)
    assert load_record(path).copies == 5


def test_learn_rejects_rssi_copy_estimate_above_observed_plus_one(tmp_path, monkeypatch):
    session = SimRig(Config(radio=RadioConfig(rx_oversample=8)))
    path = tmp_path / "profile.json"
    capture = noisy_native_capture(copies=6, rssi_tail_loss_s=-0.2, pause_s=1)
    monkeypatch.setattr(ProflameRadio, "capture", lambda *args: capture)

    result = stages.stage_learn(session, profile_path=path)
    assert result.ok, result.render()
    timing = next(check.evidence for check in result.checks if check.name == "timing")
    assert timing["observed_copies"] == [5] * 3 and timing["rssi_copies"] == 8
    assert timing["rssi_estimate_rejected"] and timing["inferred_copies"] == 5
    warning = next(check for check in result.checks if check.name == "copy_inference")
    assert warning.level is Level.WARN and "exceeds the observed maximum of 5 by more than one" in warning.message
    record = load_record(path)
    assert (record.copies, record.gap_chips) == (5, 22)


@pytest.mark.parametrize(
    ("copies", "missing", "rssi_tail_loss_s", "observed", "rssi_copies", "inferred"),
    [
        (5, (0, 2), 0, [1, 2] * 3, 5, 5),
        (6, (0,), 0.05, [5] * 3, 5, 6),
        (5, (1, 2, 3, 4), 0, [1] * 3, None, 5),
    ],
)
def test_learn_copy_inference_with_losses(
    tmp_path, monkeypatch, copies, missing, rssi_tail_loss_s, observed, rssi_copies, inferred
):
    session = SimRig(Config(radio=RadioConfig(rx_oversample=8)))
    path = tmp_path / "profile.json"
    capture = noisy_native_capture(copies=copies, missing=missing, rssi_tail_loss_s=rssi_tail_loss_s)
    monkeypatch.setattr(ProflameRadio, "capture", lambda *args: capture)
    result = stages.stage_learn(session, profile_path=path)
    assert result.ok, result.render()
    timing = next(check.evidence for check in result.checks if check.name == "timing")
    assert timing["observed_copies"] == observed
    assert timing["rssi_copies"] == rssi_copies and timing["inferred_copies"] == inferred
    assert load_record(path).copies == inferred
    if rssi_copies is None:
        assert "copy spacing and gap unavailable" in result.render()
        assert "TX will use default burst timing" in result.render()
        assert load_record(path).gap_chips is None
    else:
        assert timing["spacing_chips"] == pytest.approx(204.4, abs=0.5)


@pytest.mark.parametrize("old_gap", [19, 20])
def test_learn_warns_on_spacing_spread_and_gap_drift(tmp_path, monkeypatch, old_gap):
    session = SimRig(Config(radio=RadioConfig(rx_oversample=8)))
    path = tmp_path / "profile.json"
    save_record(LearnedRecord(SIM_REMOTE, FireplaceState(), gap_chips=old_gap), path)
    capture = noisy_native_capture(gaps=(22, 22, 24), with_rssi=False)
    monkeypatch.setattr(ProflameRadio, "capture", lambda *args: capture)
    result = stages.stage_learn(session, profile_path=path)
    assert result.ok, result.render()
    warnings = {check.name for check in result.checks if check.level is Level.WARN}
    assert warnings == {"spacing_spread", "copy_inference"} | ({"gap_drift"} if old_gap == 19 else set())
    record = load_record(path)
    assert (record.copies, record.gap_chips) == (5, 22)


@pytest.mark.parametrize(
    ("stage", "copies", "gap", "expected_gap"),
    [
        ("replay", 4, 22, 22),
        ("replay", 0, 22, 12),
        ("replay", None, 22, 12),
        ("command", 5, 7, 12),
        ("command", 10, 40, 12),
        ("command", 5, None, 12),
    ],
)
def test_transmit_stages_report_and_use_bounded_timing(
    tmp_path, operator_terminal, monkeypatch, stage, copies, gap, expected_gap
):
    session = rig()
    path = tmp_path / "profile.json"
    save_record(LearnedRecord(SIM_REMOTE, FireplaceState(light=3), copies=copies, gap_chips=gap), path)
    if copies is None or gap is None:
        payload = json.loads(path.read_text())
        del payload["copies" if copies is None else "gap_chips"]
        path.write_text(json.dumps(payload))
    prompts = []
    sim_prompt = session.prompt

    def prompt(key, text, *args, **kwargs):
        if key == "confirm_tx":
            assert not session.chip.transmitted
            prompts.append(text)
        return sim_prompt(key, text, *args, **kwargs)

    monkeypatch.setattr(session, "prompt", prompt)
    run = stages.stage_replay if stage == "replay" else stages.stage_command
    result = run(session, transmit=True, profile_path=path)
    assert result.ok, result.render()
    timing = next(check for check in result.checks if check.name == "burst_timing")
    assert timing.level is (Level.INFO if copies == 4 else Level.WARN)
    assert timing.evidence["tx_copies"] == 5 and timing.evidence["tx_gap_chips"] == expected_gap
    assert len(prompts) == 1
    timing_text, yes_prompt = prompts[0].split("Type YES", 1)
    assert timing.message in timing_text and "to transmit" in yes_prompt
    if timing.level is Level.WARN:
        assert "(defaults: learned burst timing" in timing_text
    tx = next(check for check in result.checks if check.name == "tx")
    assert f"{(5 * (182 + expected_gap) + 7) // 8} bytes" in tx.message


# --- Replay and command gating ------------------------------------------------------------------------------------
def test_replay_needs_transmit_flag(learned):
    r, path = learned
    result = stages.stage_replay(r, transmit=False, profile_path=path)
    assert result.verdict is Verdict.FAIL and r.chip.transmitted == bytearray()


def test_declined_stage_is_not_run_not_pass(learned, tmp_path):
    _, path = learned
    r = rig(confirm_tx="no")
    result = stages.stage_replay(r, transmit=True, profile_path=path)
    assert result.verdict is Verdict.NOT_RUN and "NOT RUN" in result.render()
    assert r.chip.transmitted == bytearray()


def test_replay_of_unchanged_state_passes(learned):
    r, path = learned
    baseline = path.read_bytes()
    result = stages.stage_replay(r, transmit=True, profile_path=path)
    assert result.ok, result.render()
    assert "Reception is not tested here; confirm it with the command-stage adjustments." in result.render()
    assert r.prompts[-1] == "confirm_tx" and path.read_bytes() == baseline


def test_replay_passes_if_host_misses_startcal(learned, monkeypatch):
    r, path = learned
    strobe = CC1101.strobe

    def pause_after_stx(chip, instruction, **kwargs):
        status = strobe(chip, instruction, **kwargs)
        if instruction is Strobe.STX:
            r.sleep(0.003)
        return status

    monkeypatch.setattr(CC1101, "strobe", pause_after_stx)
    result = stages.stage_replay(r, transmit=True, profile_path=path)
    assert result.ok, result.render()
    assert "states TX -> IDLE" in result.render()


@pytest.mark.parametrize("fault", ["missing_idle", "reversed_states", "airtime"])
def test_replay_requires_observed_tx_states_and_airtime(learned, monkeypatch, fault):
    r, path = learned
    send = ProflameRadio.send

    def bad_evidence(*args, **kwargs):
        report = send(*args, **kwargs)
        if fault == "missing_idle":
            report.states.remove("IDLE")
        elif fault == "reversed_states":
            report.states.reverse()
        else:
            report.duration_s *= 1.5
        return report

    monkeypatch.setattr(ProflameRadio, "send", bad_evidence)
    result = stages.stage_replay(r, transmit=True, profile_path=path)
    assert result.failed("tx_path") and r.chip.transmitted


@pytest.mark.parametrize("step", ["replay", "light", "flame"])
def test_fire_on_baseline_is_refused(learned, step):
    r, path = learned
    record = load_record(path)
    record.last_state = FireplaceState(power=True, flame=6)
    save_record(record, path)
    if step == "replay":
        result = stages.stage_replay(r, transmit=True, profile_path=path)
    else:
        result = stages.stage_command(r, transmit=True, step=step, profile_path=path)
    assert result.failed("baseline") and r.chip.transmitted == bytearray()


# --- Command stage: always back to OFF -----------------------------------------------------------------------------
@pytest.fixture
def shutdown_record(tmp_path):
    path = tmp_path / "profile.json"
    before = FireplaceState(power=True, flame=5, light=2, fan=4, front=True, aux=True, cpi=True)
    save_record(LearnedRecord(SIM_REMOTE, before, copies=5, gap_chips=22), path)
    return path, before


@pytest.mark.parametrize("gate", ["transmit", "tty", "profile", "yes"])
def test_shutdown_gates_refuse_to_send(shutdown_record, operator_terminal, monkeypatch, gate):
    from io import StringIO

    path, _ = shutdown_record
    r = rig(confirm_tx="yes" if gate == "yes" else "YES")
    if gate == "tty":
        monkeypatch.setattr(sys, "stdin", StringIO("YES\nOFF\n"))
    profile = path.with_name("missing.json") if gate == "profile" else path
    result = stages.stage_command(r, transmit=gate != "transmit", step="off", profile_path=profile)
    assert result.verdict is (Verdict.NOT_RUN if gate == "yes" else Verdict.FAIL)
    assert not r.chip.transmitted


@pytest.mark.parametrize("saved_power", [False, True])
def test_shutdown_preserves_fields_from_a_stale_baseline(shutdown_record, operator_terminal, monkeypatch, saved_power):
    path, before = shutdown_record
    record = load_record(path)
    record.last_state = replace(before, power=saved_power)
    save_record(record, path)
    payload = json.loads(path.read_text())
    payload["updated_at"] = 0
    path.write_text(json.dumps(payload))
    target = replace(before, power=False)
    r = SimRig(Config(radio=RadioConfig(frequency_hz=315_060_000, tx_power_dbm=0)))
    prompt = r.prompt

    def verify(key, text, *args, **kwargs):
        if key == "confirm_tx":
            assert target.describe() in text and "0 dBm, 315.060 MHz" in text
            assert "TX burst timing: 5 copies, 22-chip gaps" in text
            assert "Remove the OEM remote's batteries (or press OFF on it)" in text and "re-light the fire" in text
            assert not r.chip.transmitted
        else:
            assert key == "off_confirm" and load_record(path).last_state_source == "observed"
        return prompt(key, text, *args, **kwargs)

    monkeypatch.setattr(r, "prompt", verify)
    result = stages.stage_command(r, transmit=True, step="off", profile_path=path)
    assert result.ok and not any(check.name == "stale" for check in result.checks)
    frames = find_frames(bytes_to_bits(bytes(r.chip.transmitted)))
    assert [frame.frame for frame in frames] == [Frame.encode(target, SIM_REMOTE)] * 5
    saved = load_record(path)
    assert saved.last_state == target and saved.last_state_source == "commanded"


@pytest.mark.parametrize("answer", ["n", "", "maybe"])
def test_shutdown_retries_are_bounded_without_confirmation(shutdown_record, operator_terminal, answer):
    path, before = shutdown_record
    r = rig(off_confirm=answer)
    result = stages.stage_command(r, transmit=True, step="off", profile_path=path)
    assert result.failed("restore") and "possible ON" in result.render()
    frames = find_frames(bytes_to_bits(bytes(r.chip.transmitted)))
    assert [frame.frame.state() for frame in frames] == [replace(before, power=False)] * (5 * OFF_ATTEMPTS)
    assert load_record(path).last_state == before and load_record(path).last_state_source == "observed"


def test_shutdown_signal_before_off_strobe_keeps_restoring(shutdown_record, operator_terminal, monkeypatch):
    path, before = shutdown_record
    r = rig()
    strobe = CC1101.strobe
    prompt = r.prompt
    off_answers = iter(("n", "OFF"))

    def interrupt(chip, instruction, **kwargs):
        if instruction is Strobe.STX:
            signal.raise_signal(signal.SIGINT)
        return strobe(chip, instruction, **kwargs)

    def answer(key, text, *args, **kwargs):
        if key == "off_confirm":
            signal.raise_signal(signal.SIGTERM)
            return next(off_answers)
        answer = prompt(key, text, *args, **kwargs)
        signal.raise_signal(signal.SIGINT)  # a completed YES authorizes OFF even as the session is interrupted
        return answer

    monkeypatch.setattr(CC1101, "strobe", interrupt)
    monkeypatch.setattr(r, "prompt", answer)
    result = stages.stage_command(r, transmit=True, step="off", profile_path=path)
    assert result.ok and "SIGINT received during OFF restoration" in result.render()
    off = replace(before, power=False)
    frames = find_frames(bytes_to_bits(bytes(r.chip.transmitted)))
    assert [frame.frame.state() for frame in frames] == [off] * 10
    assert load_record(path).last_state == off


def test_shutdown_interrupted_before_yes_does_not_send(shutdown_record, operator_terminal, monkeypatch):
    path, _ = shutdown_record
    r = rig()

    def interrupt(key, text, *, checkpoint):
        assert key == "confirm_tx"
        signal.raise_signal(signal.SIGINT)
        checkpoint()

    monkeypatch.setattr(r, "prompt", interrupt)
    result = stages.stage_command(r, transmit=True, step="off", profile_path=path)
    assert result.verdict is Verdict.NOT_RUN and "nothing sent" in result.render()
    assert not r.chip.transmitted


def test_shutdown_clears_saved_thermostat_mode(shutdown_record, operator_terminal):
    path, before = shutdown_record
    save_record(LearnedRecord(SIM_REMOTE, replace(before, thermostat=True)), path)
    r = rig()
    result = stages.stage_command(r, transmit=True, step="off", profile_path=path)
    assert result.ok, result.render()
    target = replace(before, power=False, thermostat=False)
    frames = find_frames(bytes_to_bits(bytes(r.chip.transmitted)))
    assert [frame.frame.state() for frame in frames] == [target] * 5
    saved = load_record(path)
    assert saved.last_state == target and saved.last_state_source == "commanded"


def test_command_light_restores_previous_light(learned):
    r, path = learned
    before = load_record(path).last_state
    result = stages.stage_command(r, transmit=True, step="light", profile_path=path)
    assert result.ok, result.render()
    assert last_sent_state(r) == before


def test_command_flame_ends_with_off_sent_and_confirmed(learned):
    r, path = learned
    result = stages.stage_command(r, transmit=True, step="flame", profile_path=path)
    assert result.ok, result.render()
    assert last_sent_state(r).power is False
    assert load_record(path).last_state.power is False


def test_command_flame_restores_even_without_confirmation_of_effect(tmp_path, operator_terminal):
    path = tmp_path / "p.json"
    r = rig(effect="n")
    assert stages.stage_learn(r, seconds=20, profile_path=path).ok
    result = stages.stage_command(r, transmit=True, step="flame", profile_path=path)
    assert result.failed("effect")
    assert last_sent_state(r).power is False and load_record(path).last_state.power is False


def test_command_flame_retries_off_after_radio_errors(learned, monkeypatch):
    r, path = learned
    real_send, calls = command.send, []

    def flaky(rig_, record, state, **kwargs):
        calls.append(state.power)
        if not state.power and calls.count(False) == 1:
            return command.SendOutcome(False, "transmission failed: simulated SPI fault")
        return real_send(rig_, record, state, **kwargs)

    monkeypatch.setattr(command, "send", flaky)
    result = stages.stage_command(r, transmit=True, step="flame", profile_path=path)
    assert result.ok, result.render()
    assert any(c.name == "restore_attempt1" and c.level is Level.WARN for c in result.checks)
    assert last_sent_state(r).power is False


def test_command_flame_reports_loudly_when_off_cannot_be_sent(learned, monkeypatch):
    r, path = learned
    real_send = command.send

    def off_always_fails(rig_, record, state, **kwargs):
        if not state.power:
            return command.SendOutcome(False, "transmission failed: simulated")
        return real_send(rig_, record, state, **kwargs)

    monkeypatch.setattr(command, "send", off_always_fails)
    result = stages.stage_command(r, transmit=True, step="flame", profile_path=path)
    assert any("COULD NOT CONFIRM OFF" in c.message for c in failing(result))
    assert load_record(path).last_state.power is True  # the record says the fire may be ON


def test_command_flame_resends_off_when_operator_says_still_on(learned):
    r, path = learned
    answers = iter(["n", "OFF"])
    real_prompt = r.prompt
    r.prompt = lambda key, text, timeout_s=None, **kwargs: (
        next(answers) if key == "off_confirm" else real_prompt(key, text, timeout_s, **kwargs)
    )
    result = stages.stage_command(r, transmit=True, step="flame", profile_path=path)
    assert result.ok, result.render()
    assert any(c.name == "restore_attempt1" for c in result.checks)


@pytest.mark.parametrize("exc", [KeyboardInterrupt, OperatorAbortError])
def test_command_flame_interrupted_still_turns_off(learned, exc):
    r, path = learned
    real_prompt = r.prompt

    def interrupt(key, text, timeout_s=None, **kwargs):
        if key == "effect":
            raise exc()
        return real_prompt(key, text, timeout_s, **kwargs)

    r.prompt = interrupt
    result = stages.stage_command(r, transmit=True, step="flame", profile_path=path)
    assert any(c.name == "interrupted" for c in result.checks)
    assert last_sent_state(r).power is False and load_record(path).last_state.power is False


def test_command_flame_records_possible_on_state_before_igniting(learned, monkeypatch):
    r, path = learned
    seen = []
    real_send = command.send

    def spy(rig_, record, state, **kwargs):
        if state.power:
            seen.append(json.loads(path.read_text())["last_state"]["power"])
        return real_send(rig_, record, state, **kwargs)

    monkeypatch.setattr(command, "send", spy)
    stages.stage_command(r, transmit=True, step="flame", profile_path=path)
    assert seen == [True]


# --- CLI, prompts, store, monitor -----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["ladder", "--sim"], cli.EXIT_PASS),
        (["diag", "spi", "--sim", "miso_open"], cli.EXIT_FAIL),
        (["diag", "spi", "--sim", "--gdo0", "25", "--gdo2", "25"], cli.EXIT_USAGE),
        (["diag", "spi", "--sim", "nonexistent_fault"], cli.EXIT_USAGE),
        (["sim-faults"], cli.EXIT_PASS),
    ],
)
def test_cli_exit_codes(argv, code, capsys):
    assert cli.main(argv) == code


@pytest.mark.parametrize("argv", [["diag", "spi", "--sim", "--gdo0", "9"], ["diag", "spi", "--sim", "--hz", "0"]])
def test_cli_rejects_out_of_range_arguments(argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2


def test_cli_transmit_stage_without_profile_fails(tmp_path, capsys, operator_terminal):
    assert (
        cli.main(["diag", "replay", "--sim", "--transmit", "--profile", str(tmp_path / "none.json")]) == cli.EXIT_FAIL
    )
    assert "no usable learned profile" in capsys.readouterr().out


@pytest.mark.parametrize("stage", ["replay", "command"])
def test_cli_transmit_stages_reject_noninteractive_stdin(learned, monkeypatch, capsys, stage):
    from io import StringIO

    _, path = learned
    original = path.read_bytes()
    monkeypatch.setattr(sys, "stdin", StringIO("YES\ny\nOFF\n"))
    args = ["diag", stage, "--sim", "--transmit", "--profile", str(path)]
    assert cli.main(args) == cli.EXIT_FAIL
    assert "stdin must be a TTY" in capsys.readouterr().out
    assert path.read_bytes() == original


def test_cli_flame_passes_with_interactive_stdin(learned, capsys):
    _, path = learned
    args = ["diag", "command", "--sim", "--transmit", "--step", "flame", "--profile", str(path)]
    assert cli.main(args) == cli.EXIT_PASS
    assert "Stage 7 · command RESULT: PASS" in capsys.readouterr().out
    assert not load_record(path).last_state.power


@pytest.mark.parametrize("stage", [stages.stage_replay, stages.stage_command])
def test_transmit_yes_prompt_shows_configured_power_and_frequency(learned, monkeypatch, stage):
    _, path = learned
    session = SimRig(Config(radio=RadioConfig(frequency_hz=315_060_000, tx_power_dbm=0)))
    prompts = []

    def decline(key, text):
        prompts.append((key, text))
        return "n"

    monkeypatch.setattr(session, "prompt", decline)
    result = stage(session, transmit=True, profile_path=path)
    assert result.verdict is Verdict.NOT_RUN and len(prompts) == 1
    key, prompt = prompts[0]
    assert key == "confirm_tx" and "0 dBm, 315.060 MHz" in prompt and "Type YES" in prompt


def test_learn_reports_storage_failure_as_such(tmp_path, monkeypatch):
    from smartfire.bringup.stages import stage5_learn

    def disk_full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(stage5_learn, "save_record", disk_full)
    result = stages.stage_learn(rig(), profile_path=tmp_path / "profile.json")
    assert result.failed("saved")
    assert not result.failed("transport")
    assert "disk full" in result.render()


def test_cli_monitor_reports_malformed_profile_before_starting(tmp_path, capsys):
    profile = tmp_path / "profile.json"
    profile.write_text("[]")
    log = tmp_path / "monitor.jsonl"
    assert (
        cli.main(
            [
                "monitor",
                "--sim",
                "--profile",
                str(profile),
                "--log",
                str(log),
            ]
        )
        == cli.EXIT_USAGE
    )
    assert "invalid profile" in capsys.readouterr().err
    assert not log.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="select() on pipes is POSIX-only")
def test_hardware_prompt_times_out_and_reads_answers(monkeypatch, capfd):
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as reader:
        monkeypatch.setattr(sys, "stdin", reader)
        prompt = HardwareRig(Config()).prompt
        assert prompt("k", "q? ", timeout_s=0.05) == ""
        os.write(write_fd, b"YES\n")
        assert prompt("k", "q? ", timeout_s=1.0) == "YES"
    os.close(write_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="select() on pipes is POSIX-only")
def test_timed_prompt_requires_a_complete_line(monkeypatch):
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(read_fd) as reader:
            monkeypatch.setattr(sys, "stdin", reader)
            os.write(write_fd, b"OFF")
            assert HardwareRig(Config()).prompt("beep", "q? ", timeout_s=0.02) == ""
    finally:
        os.close(write_fd)


@pytest.mark.parametrize(
    "key", ["confirm_tx", "effect", "off_confirm", "adjust_confirm", "adjust_beep", "adjust_effect"]
)
def test_safety_prompts_reject_piped_off(monkeypatch, key):
    if os.name == "posix":
        import termios

        monkeypatch.setattr(termios, "tcflush", lambda *_: None)
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as stdin:
        with os.fdopen(write_fd, "wb") as writer:
            writer.write(b"OFF\n")
        monkeypatch.setattr(sys, "stdin", stdin)
        assert HardwareRig(Config()).prompt(key, "Safety prompt: ") == ""


@pytest.mark.skipif(os.name != "posix", reason="terminal input flushing requires POSIX")
def test_safety_prompt_treats_failed_terminal_flush_as_no_answer(monkeypatch):
    import pty
    import termios

    def failed_flush(stream, queue):
        assert stream is sys.stdin and queue == termios.TCIFLUSH
        raise termios.error("terminal disconnected")

    master, slave = pty.openpty()
    try:
        with os.fdopen(slave) as stdin:
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(termios, "tcflush", failed_flush)
            os.write(master, b"OFF\n")
            assert HardwareRig(Config()).prompt("off_confirm", "Safety prompt: ", timeout_s=0.5) == ""
    finally:
        os.close(master)


@pytest.mark.skipif(os.name != "posix", reason="pseudoterminal requires POSIX")
def test_typed_ahead_off_never_confirms_restoration(learned, monkeypatch, capfd):
    import pty
    import select

    sim, path = learned
    terminal = HardwareRig(Config())
    terminal.clock = sim.clock
    sim_prompt, wait = sim.prompt, select.select
    master, slave = pty.openpty()

    def poll(readers, writers, errors, timeout):
        ready = wait(readers, writers, errors, 0)
        if not ready[0]:
            assert timeout == pytest.approx(30.0)
            sim.sleep(timeout)
        return ready

    def prompt(key, text, timeout_s=None, **kwargs):
        if key == "off_confirm":
            os.write(master, b"OFF\n")
            assert wait([slave], [], [], 1)[0] == [slave]
            return terminal.prompt(key, text, timeout_s, **kwargs)
        return sim_prompt(key, text, timeout_s, **kwargs)

    try:
        with os.fdopen(slave) as stdin:
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(select, "select", poll)
            monkeypatch.setattr(sim, "prompt", prompt)
            result = stages.stage_command(sim, transmit=True, step="flame", profile_path=path)
    finally:
        os.close(master)
    assert result.verdict is Verdict.NOT_RUN, result.render()
    assert "OFF sent, but not confirmed" in result.render()
    assert last_sent_state(sim).power is False and load_record(path).last_state.power


@pytest.mark.skipif(os.name != "posix", reason="pseudoterminal requires POSIX")
@pytest.mark.parametrize(
    ("key", "fresh", "expected"),
    [
        ("confirm_tx", b" YES ", " YES "),
        ("effect", b"fresh", "fresh"),
        ("off_confirm", b"fresh", "fresh"),
        ("adjust_confirm", b" YES ", " YES "),
        ("adjust_beep", b"fresh", "fresh"),
        ("adjust_effect", b"fresh", "fresh"),
    ],
)
def test_safety_prompts_flush_queued_input_and_accept_fresh_input(monkeypatch, capfd, key, fresh, expected):
    import pty
    import select

    master, slave = pty.openpty()
    wait = select.select

    def poll(readers, writers, errors, timeout):
        if not wait(readers, writers, errors, 0)[0]:
            os.write(master, fresh + b"\n")
        return wait(readers, writers, errors, timeout)

    try:
        with os.fdopen(slave) as stdin:
            monkeypatch.setattr(sys, "stdin", stdin)
            os.write(master, b"queued\n")
            assert wait([slave], [], [], 1)[0] == [slave]
            monkeypatch.setattr(select, "select", poll)
            assert HardwareRig(Config()).prompt(key, "Safety prompt: ", timeout_s=0.5) == expected
    finally:
        os.close(master)


@pytest.mark.skipif(os.name != "posix", reason="pseudoterminal requires POSIX")
def test_ctrl_c_flush_after_select_keeps_off_retry_on_deadline(shutdown_record, monkeypatch, capfd):
    import pty
    import select
    import termios
    import time

    path, before = shutdown_record
    sim = rig()
    terminal = HardwareRig(Config())
    terminal.clock = sim.clock
    sim_prompt, wait, read = sim.prompt, select.select, os.read
    master, slave = pty.openpty()
    confirmations = []
    flushed = False

    def poll(readers, writers, errors, timeout):
        nonlocal flushed
        if len(confirmations) == 1:
            if flushed:
                sim.sleep(timeout)
                return [], [], []
            os.write(master, b"OFF\n")
            ready = wait(readers, writers, errors, 1)
            assert ready[0] == [slave]
            os.write(master, b"\x03")
            deadline = time.monotonic() + 1
            while wait(readers, writers, errors, 0)[0]:
                assert time.monotonic() < deadline, "Ctrl-C must flush the queued confirmation"
                time.sleep(0.001)
            # This PTY has no foreground process group. Deliver the associated signal here.
            signal.raise_signal(signal.SIGINT)
            flushed = True
            return ready
        if not wait(readers, writers, errors, 0)[0]:
            os.write(master, b"OFF\n")
        return wait(readers, writers, errors, 1)

    def checked_read(fd, count):
        if fd == slave:
            assert not os.get_blocking(fd), "a read after the input flush must not block"
        return read(fd, count)

    def prompt(key, text, timeout_s=None, **kwargs):
        if key == "off_confirm":
            assert os.get_blocking(slave)
            confirmations.append(sim.clock())
            answer = terminal.prompt(key, text, timeout_s, **kwargs)
            assert os.get_blocking(slave)
            return answer
        return sim_prompt(key, text, timeout_s, **kwargs)

    try:
        with os.fdopen(slave) as stdin:
            attrs = termios.tcgetattr(slave)
            attrs[3] = (attrs[3] | termios.ISIG | termios.ICANON) & ~termios.NOFLSH
            attrs[6][termios.VINTR] = b"\x03"
            termios.tcsetattr(slave, termios.TCSANOW, attrs)
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(select, "select", poll)
            monkeypatch.setattr(os, "read", checked_read)
            monkeypatch.setattr(sim, "prompt", prompt)
            result = stages.stage_command(sim, transmit=True, step="off", profile_path=path)
    finally:
        monkeypatch.setattr(os, "read", read)
        os.close(master)
    assert flushed and result.ok, result.render()
    assert "SIGINT received during OFF restoration" in result.render()
    assert len(confirmations) == 2
    assert OFF_CONFIRM_TIMEOUT_S < confirmations[1] - confirmations[0] < OFF_CONFIRM_TIMEOUT_S + 1
    frames = find_frames(bytes_to_bits(bytes(sim.chip.transmitted)))
    assert [frame.frame.state() for frame in frames] == [replace(before, power=False)] * 10


@pytest.mark.skipif(os.name != "posix", reason="pseudoterminal requires POSIX")
def test_safety_prompt_discards_input_arriving_just_before_display(monkeypatch, capfd):
    import pty
    import select

    rig = HardwareRig(Config())
    master, slave = pty.openpty()
    show, wait = rig._show_prompt, select.select

    def display(text):
        os.write(master, b"YES\n")
        assert wait([slave], [], [], 1)[0] == [slave]
        return show(text)

    def poll(readers, writers, errors, timeout):
        if not wait(readers, writers, errors, 0)[0]:
            os.write(master, b"n\n")
        return wait(readers, writers, errors, timeout)

    try:
        with os.fdopen(slave) as stdin:
            monkeypatch.setattr(sys, "stdin", stdin)
            monkeypatch.setattr(rig, "_show_prompt", display)
            monkeypatch.setattr(select, "select", poll)
            assert rig.prompt("adjust_confirm", "Type YES to transmit: ", timeout_s=0.5) == "n"
    finally:
        os.close(master)


def test_prompt_refuses_expired_monotonic_deadline(monkeypatch):
    import select

    session = HardwareRig(Config())
    session.clock = lambda: 20.0

    def should_not_read(*args):
        pytest.fail("an expired prompt must not wait for terminal input")

    monkeypatch.setattr(select, "select", should_not_read)
    assert session.prompt("effect", "q? ", deadline=19.0) == ""


@pytest.mark.skipif(sys.platform == "win32", reason="full-pipe test requires POSIX")
def test_timed_prompt_handles_backpressured_stdout_without_waiting(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from io import StringIO

    monkeypatch.setattr(sys, "stdin", StringIO())
    read_fd, write_fd = os.pipe()
    try:
        with os.fdopen(write_fd, "w") as output:
            fd = output.fileno()
            os.set_blocking(fd, False)
            with pytest.raises(BlockingIOError):
                while True:
                    os.write(fd, b"x" * 4096)
            os.set_blocking(fd, True)
            monkeypatch.setattr(sys, "stdout", output)
            prompt = HardwareRig(Config()).prompt
            with ThreadPoolExecutor(max_workers=1) as worker:
                response = worker.submit(prompt, "beep", "Did it beep? ", 0.05)
                try:
                    assert response.result(timeout=1) == ""
                    assert os.get_blocking(fd)
                finally:
                    os.read(read_fd, 65536)  # Release a blocked writer if the regression recurs.
    finally:
        os.close(read_fd)


def test_rig_releases_gpio_even_if_spi_close_fails(monkeypatch):
    from unittest.mock import Mock

    session = rig()
    gpio = Mock()
    spi = Mock()
    spi.close.side_effect = OSError("SPI close failed")
    monkeypatch.setattr(session.chip, "close", spi.close)
    monkeypatch.setattr(session.gpio, "close", gpio.close)
    session.radio()
    assert session.open_gpio((session.cfg.wiring.gdo0_line,)) is session.gpio
    with pytest.raises(OSError, match="SPI close failed"):
        session.close()
    gpio.close.assert_called_once()
    session.close()
    spi.close.assert_called_once()
    gpio.close.assert_called_once()


@pytest.mark.skipif(os.name != "posix", reason="flock requires POSIX")
def test_hardware_rigs_keep_exclusive_radio_lock_until_close(tmp_path, monkeypatch, capsys):
    from unittest.mock import Mock

    from smartfire.bringup import rig as rig_module

    path = tmp_path / "config" / "radio.lock"
    first, second = (HardwareRig(Config(), lock_path=path) for _ in range(2))
    spi, gpio = Mock(), Mock()
    monkeypatch.setattr(rig_module, "SpidevTransport", spi)
    monkeypatch.setattr(rig_module, "GpiodInputs", gpio)

    def fail_close_while_locked():
        with pytest.raises(RadioInUseError, match="radio in use by another smartfire process"):
            second.open_gpio((24,))
        raise OSError("SPI close failed")

    spi.return_value.close.side_effect = fail_close_while_locked
    try:
        first.radio()
        first.open_gpio((24,))
        with pytest.raises(RadioInUseError, match="radio in use by another smartfire process"):
            second.radio()
        monkeypatch.setattr(cli, "HardwareRig", lambda config: second)
        assert cli.main(["ladder"]) == cli.EXIT_FAIL
        assert capsys.readouterr().err == "FAIL  radio in use by another smartfire process\n"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        with pytest.raises(OSError, match="SPI close failed"):
            first.close()
        spi.assert_called_once()
        gpio.assert_called_once()
        gpio.return_value.close.assert_called_once()
        with second:
            second.open_gpio((25,))
        assert gpio.call_count == 2
    finally:
        first.close()
        second.close()


def test_store_rejects_malformed_records(tmp_path):
    path = tmp_path / "p.json"
    save_record(LearnedRecord(SIM_REMOTE, FireplaceState()), path)
    good = json.loads(path.read_text())
    for bad in (
        good | {"extra": 1},
        good | {"copies": "5"},
        good | {"gap_chips": True},
        good | {"frequency_hz": 433_920_000},
        good | {"last_state": []},
        good | {"updated_at": True},
        good | {"updated_at": float("nan")},
        good | {"updated_at": 10**400},
    ):
        path.write_text(json.dumps(bad))
        with pytest.raises((ValueError, TypeError)):
            load_record(path)


def test_store_write_ignores_a_stale_world_readable_temp_file(tmp_path):
    path = tmp_path / "cfg" / "p.json"
    path.parent.mkdir()
    stale = path.parent / "profile.tmp"
    stale.write_text("x")
    stale.chmod(0o644)
    save_record(LearnedRecord(SIM_REMOTE, FireplaceState()), path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_burst_monitor_reports_each_burst_once():
    events, t = [], [0.0]
    monitor = BurstMonitor(oversample=4, profile=SIM_REMOTE, on_burst=events.append, now=lambda: t[0])
    quiet = [0] * 2400
    chips = quiet + burst_chips(Frame.encode(FireplaceState(light=2), SIM_REMOTE)) + quiet
    data = chips_to_bytes([c for c in chips for _ in range(4)])
    for i in range(0, len(data), 120):  # small chunks, as the RX loop delivers them
        t[0] += 0.05
        monitor.feed(data[i : i + 120])
    monitor.finish()
    assert len(events) == 1 and events[0].copies == 5 and events[0].matches_profile is True
    assert events[0].merged == 0


def test_monitor_tiny_keep_window_does_not_retain_the_entire_capture(monkeypatch):
    seen_sizes = []
    decode = monitor_module.decode_sample_bursts

    def track(report, oversample):
        seen_sizes.append(len(report.data))
        return decode(report, oversample)

    monkeypatch.setattr(monitor_module, "decode_sample_bursts", track)
    monitor = BurstMonitor(oversample=1, timing=Timing(monitor_window_s=0.001, monitor_keep_s=0.00001))
    for _ in range(4):
        monitor.feed(bytes(4))
    assert seen_sizes == [4, 4, 4, 4]


def test_monitor_logs_peak_and_merged_bursts_privately(tmp_path, monkeypatch):
    r = rig()
    radio = r.proflame()
    log_path = tmp_path / "runs" / "monitor.jsonl"
    burst = burst_chips(Frame.encode(FireplaceState(light=2), SIM_REMOTE))
    quiet = [0] * (2400 - len(burst))
    oversample = r.cfg.radio.rx_oversample
    windows = [quiet + burst + quiet + burst, quiet + burst, quiet + quiet]

    def capture(seconds, *, on_data, on_gap, rssi_every_s, stop_on_rssi):
        assert rssi_every_s == 0.02
        for offset, (chips, peak) in enumerate(zip(windows, (-48, -45, -30), strict=True)):
            assert not stop_on_rssi(offset + 0.1, -100)
            assert not stop_on_rssi(offset + 0.5, peak)
            on_data(chips_to_bytes([chip for chip in chips for _ in range(oversample)]))
        return RxReport()

    monkeypatch.setattr(radio, "prepare_receive", lambda: None)
    monkeypatch.setattr(radio, "capture", capture)
    events = monitor_module.run_monitor(radio, 1, log_path, SIM_REMOTE)
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(log_path.parent.stat().st_mode) == 0o700
    assert len(events) == 1
    line = json.loads(log_path.read_text())
    assert line["copies"] == 5 and line["merged"] == 2 and line["peak_rssi_dbm"] == -45
    assert line["matches_profile"] is True
    assert line.keys() == {"t", "iso", "state", "copies", "matches_profile", "peak_rssi_dbm", "merged"}


def test_monitor_dedup_covers_configured_windows():
    timing = Timing(monitor_window_s=6, monitor_keep_s=2)
    assert timing.monitor_dedup_s == 8.5


def test_invalid_state_is_rejected_before_spi_is_opened(learned, monkeypatch):
    r, path = learned
    record = load_record(path)
    opened = []

    def broken_radio(*args, **kwargs):
        opened.append(True)
        raise OSError("SPI must not be opened before policy validation")

    monkeypatch.setattr(r, "radio", broken_radio)
    outcome = command.send(r, record, replace(record.last_state, thermostat=True))
    assert not outcome.ok and outcome.message.startswith("refused: thermostat/SMART")
    assert opened == []

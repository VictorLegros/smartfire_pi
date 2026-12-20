# SPDX-License-Identifier: GPL-3.0-or-later
"""Every legal procedure transition and the terminal safety outcomes."""

import signal
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from smartfire.bringup import command, stages
from smartfire.bringup.flame_test import TRANSITIONS, FlameEvent, FlameState, FlameTest, transition
from smartfire.bringup.report import Verdict
from smartfire.bringup.rig import SimRig
from smartfire.cc1101.driver import CC1101
from smartfire.cc1101.registers import Strobe
from smartfire.config import OFF_SEND_RESERVE_S, Config
from smartfire.store import load_record

pytestmark = pytest.mark.usefixtures("operator_terminal")

EXPECTED_TRANSITIONS = [
    (FlameState.ARMED, FlameEvent.IGNITE, FlameState.IGNITING),
    (FlameState.ARMED, FlameEvent.ABORT, FlameState.ABORTED),
    (FlameState.IGNITING, FlameEvent.TRANSMITTED, FlameState.AWAITING_EFFECT),
    (FlameState.IGNITING, FlameEvent.ABORT, FlameState.ABORTED),
    (FlameState.AWAITING_EFFECT, FlameEvent.ABORT, FlameState.ABORTED),
    (FlameState.IGNITING, FlameEvent.RESTORE, FlameState.RESTORING),
    (FlameState.AWAITING_EFFECT, FlameEvent.RESTORE, FlameState.RESTORING),
    (FlameState.ABORTED, FlameEvent.RESTORE, FlameState.RESTORING),
    (FlameState.RESTORING, FlameEvent.SENT_OFF, FlameState.AWAITING_OFF_CONFIRMATION),
    (FlameState.RESTORING, FlameEvent.RESTORED, FlameState.LIGHT_RESTORED),
    (FlameState.AWAITING_OFF_CONFIRMATION, FlameEvent.CONFIRMED, FlameState.OFF_CONFIRMED),
    (FlameState.AWAITING_OFF_CONFIRMATION, FlameEvent.UNANSWERED, FlameState.OFF_UNCONFIRMED),
    (FlameState.AWAITING_OFF_CONFIRMATION, FlameEvent.RETRY_OFF, FlameState.RESTORING),
    (FlameState.RESTORING, FlameEvent.EXHAUSTED, FlameState.OFF_FAILED),
]


@pytest.mark.parametrize(("origin", "event", "destination"), EXPECTED_TRANSITIONS)
def test_each_flame_transition(origin, event, destination):
    assert transition(origin, event) is destination


def test_transition_cases_cover_the_complete_procedure():
    assert {(origin, event) for origin, event, _ in EXPECTED_TRANSITIONS} == set(TRANSITIONS)


@pytest.mark.parametrize(
    "terminal", [FlameState.LIGHT_RESTORED, FlameState.OFF_CONFIRMED, FlameState.OFF_UNCONFIRMED, FlameState.OFF_FAILED]
)
@pytest.mark.parametrize("event", list(FlameEvent))
def test_terminal_states_cannot_ignite_or_restart(terminal, event):
    with pytest.raises(ValueError, match="illegal flame-test transition"):
        transition(terminal, event)


@pytest.mark.parametrize("state", [FlameState.ARMED, FlameState.IGNITING, FlameState.AWAITING_EFFECT])
def test_abort_always_routes_through_restoring(state):
    aborted = transition(state, FlameEvent.ABORT)
    assert aborted is FlameState.ABORTED
    assert transition(aborted, FlameEvent.RESTORE) is FlameState.RESTORING


@pytest.mark.parametrize(
    ("answer", "terminal", "attempts"),
    [
        ("OFF", FlameState.OFF_CONFIRMED, 1),
        ("", FlameState.OFF_UNCONFIRMED, 1),
        ("n", FlameState.OFF_FAILED, 3),
        ("y", FlameState.OFF_FAILED, 3),
    ],
)
def test_procedure_terminal_states_and_fixed_off_attempts(tmp_path, monkeypatch, answer, terminal, attempts):
    rig = SimRig(Config(), answers={"off_confirm": answer})
    path = tmp_path / "profile.json"
    assert stages.stage_learn(rig, profile_path=path).ok
    real_send = command.send
    off_calls, states = [], []
    real_advance = FlameTest.advance

    def send(rig, record, state, **kwargs):
        if not state.power:
            off_calls.append(state)
        return real_send(rig, record, state, **kwargs)

    def advance(self, event):
        real_advance(self, event)
        states.append(self.state)

    monkeypatch.setattr(command, "send", send)
    monkeypatch.setattr(FlameTest, "advance", advance)
    result = stages.stage_command(rig, transmit=True, step="flame", profile_path=path)
    assert states[-1] is terminal
    assert len(off_calls) == attempts
    assert load_record(path).last_state.power is (terminal is not FlameState.OFF_CONFIRMED)
    if terminal is FlameState.OFF_FAILED:
        assert result.failed("restore") and "COULD NOT CONFIRM OFF" in result.render()
    elif terminal is FlameState.OFF_UNCONFIRMED:
        assert "off_confirmed" in result.missing and not result.ok
    else:
        assert result.ok


@pytest.mark.parametrize("name", ["SIGINT", "SIGHUP", "SIGTERM", "SIGTSTP", "SIGQUIT", "SIGTTIN", "SIGTTOU"])
def test_session_signals_handle_job_control_and_restore_handlers(tmp_path, monkeypatch, name):
    if not hasattr(signal, name):
        pytest.skip(f"{name} is unavailable")
    signum = getattr(signal, name)
    ignored = name in {"SIGTTIN", "SIGTTOU"}
    rig = SimRig(Config())
    path = tmp_path / "profile.json"
    assert stages.stage_learn(rig, profile_path=path).ok
    previous_handler = signal.getsignal(signum)
    real_prompt, real_advance = rig.prompt, FlameTest.advance
    states = []

    def prompt(key, text, timeout_s=None, **kwargs):
        if key == "effect":
            handler = signal.getsignal(signum)
            assert (handler == signal.SIG_IGN) is ignored
            if name in {"SIGTSTP", "SIGQUIT"}:
                assert callable(handler)
            signal.raise_signal(signum)
        return real_prompt(key, text, timeout_s, **kwargs)

    def advance(self, event):
        real_advance(self, event)
        states.append(self.state)

    monkeypatch.setattr(rig, "prompt", prompt)
    monkeypatch.setattr(FlameTest, "advance", advance)
    result = stages.stage_command(rig, transmit=True, step="flame", profile_path=path)
    assert states == [
        FlameState.IGNITING,
        FlameState.AWAITING_EFFECT,
        *([] if ignored else [FlameState.ABORTED]),
        FlameState.RESTORING,
        FlameState.AWAITING_OFF_CONFIRMATION,
        FlameState.OFF_CONFIRMED,
    ]
    assert signal.getsignal(signum) == previous_handler
    assert result.ok is ignored
    if not ignored:
        assert f"interrupted ({name})" in result.render()
    assert not load_record(path).last_state.power
    assert not result.failed("restore")


@pytest.fixture
def learned(tmp_path):
    rig = SimRig(Config())
    path = tmp_path / "profile.json"
    assert stages.stage_learn(rig, profile_path=path).ok
    return rig, path


def flame(rig, path, **kwargs):
    return stages.stage_command(rig, transmit=True, step="flame", profile_path=path, **kwargs)


@pytest.mark.parametrize("failure", ["rejected", "wrong_destination"])
def test_invalid_restore_transition_cannot_skip_off(learned, monkeypatch, failure):
    rig, path = learned
    advance = FlameTest.advance

    def reject_restore(self, event):
        if event in {FlameEvent.RESTORE, FlameEvent.SENT_OFF}:
            if failure == "rejected":
                raise ValueError(f"rejected {event.name}")
            self.state = FlameState.OFF_FAILED
        else:
            advance(self, event)

    monkeypatch.setattr(FlameTest, "advance", reject_restore)
    result = flame(rig, path)
    assert result.failed("procedure_state")
    assert any(check.name == "off_confirmed" for check in result.checks)
    assert not load_record(path).last_state.power


def test_short_spi_response_during_restore_retries_off(learned, monkeypatch):
    rig, path = learned
    xfer, prompt = rig.chip.xfer, rig.prompt
    short_reply = False

    def arm_short_reply(key, text, *args, **kwargs):
        nonlocal short_reply
        if key == "effect":
            short_reply = True
        return prompt(key, text, *args, **kwargs)

    def xfer_once_short(data):
        nonlocal short_reply
        if short_reply:
            short_reply = False
            return []
        return xfer(data)

    monkeypatch.setattr(rig, "prompt", arm_short_reply)
    monkeypatch.setattr(rig.chip, "xfer", xfer_once_short)
    result = flame(rig, path)
    assert result.ok, result.render()
    assert any(check.name == "restore_attempt1" and "returned 0 of" in check.message for check in result.checks)
    assert "off_confirm" in rig.prompts
    assert not load_record(path).last_state.power


def test_failed_possible_on_write_refuses_ignition(learned, monkeypatch):
    rig, path = learned
    original = path.read_bytes()

    def disk_full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(command, "save_record", disk_full)
    result = flame(rig, path)
    assert result.failed("save")
    assert not rig.chip.transmitted and "effect" not in rig.prompts
    assert path.read_bytes() == original


def test_failed_ignite_transition_keeps_possible_on_without_sending(learned, monkeypatch):
    rig, path = learned
    advance = FlameTest.advance

    def reject_ignite(self, event):
        if event is FlameEvent.IGNITE:
            raise ValueError("rejected IGNITE")
        advance(self, event)

    monkeypatch.setattr(FlameTest, "advance", reject_ignite)
    result = flame(rig, path)
    assert result.verdict is Verdict.FAIL and result.failed("command_error")
    assert "rejected IGNITE" in result.render()
    assert not rig.chip.transmitted and rig.prompts == ["press_buttons", "confirm_tx"]
    assert load_record(path).last_state.power


def test_ignition_budget_is_checked_after_calibration_and_before_key(learned, monkeypatch):
    rig, path = learned
    calibrate, strobe = CC1101.calibrate, CC1101.strobe
    time_limit = 10.0
    keyed = []
    calibrations = []

    def slow_first_calibration(chip, *args, **kwargs):
        calibrations.append(chip)
        if len(calibrations) == 1:
            rig.sleep(time_limit - OFF_SEND_RESERVE_S)
        return calibrate(chip, *args, **kwargs)

    def track_key(chip, instruction, **kwargs):
        if instruction is Strobe.STX:
            keyed.append(instruction)
        return strobe(chip, instruction, **kwargs)

    monkeypatch.setattr(CC1101, "calibrate", slow_first_calibration)
    monkeypatch.setattr(CC1101, "strobe", track_key)
    result = flame(rig, path, on_seconds=time_limit)
    assert "flame deadline" in result.render()
    assert result.failed("tx")
    assert len(calibrations) == 2
    assert keyed == [Strobe.STX] and "effect" not in rig.prompts
    assert not load_record(path).last_state.power


def test_signal_before_ignition_strobe_only_allows_off_restoration(learned, monkeypatch):
    rig, path = learned
    strobe, chip_strobe = CC1101.strobe, rig.chip._strobe
    interrupted = False
    keyed = []

    def signal_before_ignition(chip, instruction, **kwargs):
        nonlocal interrupted
        if instruction is Strobe.STX and not interrupted:
            interrupted = True
            signal.raise_signal(signal.SIGINT)
        return strobe(chip, instruction, **kwargs)

    def track_key(instruction):
        if instruction == Strobe.STX:
            keyed.append(instruction)
        chip_strobe(instruction)

    monkeypatch.setattr(CC1101, "strobe", signal_before_ignition)
    monkeypatch.setattr(rig.chip, "_strobe", track_key)
    result = flame(rig, path)
    assert "interrupted (SIGINT)" in result.render() and "operator confirmed the fire is OFF" in result.render()
    assert keyed == [Strobe.STX] and "effect" not in rig.prompts
    assert not load_record(path).last_state.power


def test_effect_wait_uses_remaining_budget(learned, monkeypatch):
    rig, path = learned
    prompt = rig.prompt
    time_limit = 10.0
    waits = []

    def observe(key, text, timeout_s=None, **kwargs):
        if key == "effect":
            remaining = kwargs["deadline"] - rig.clock()
            waits.append(remaining)
            rig.sleep(remaining)
        return prompt(key, text, timeout_s, **kwargs)

    monkeypatch.setattr(rig, "prompt", observe)
    start = rig.clock()
    result = flame(rig, path, on_seconds=time_limit)
    assert 0 < waits[0] < time_limit - OFF_SEND_RESERVE_S
    assert rig.clock() - start < time_limit
    assert result.failed("effect")
    assert not load_record(path).last_state.power


@pytest.mark.skipif(not hasattr(signal, "pthread_kill"), reason="thread-directed signals require POSIX")
def test_thread_directed_signal_during_off_preserves_retries_and_verdict(learned, monkeypatch):
    rig, path = learned
    prompt = rig.prompt
    worker_ready = threading.Event()
    worker_stop = threading.Event()
    worker = threading.Thread(target=lambda: (worker_ready.set(), worker_stop.wait()))
    worker.start()
    saved = signal.getsignal(signal.SIGTERM)
    replies = iter(["n", "OFF"])

    def answer(key, text, timeout_s=None, **kwargs):
        if key == "off_confirm":
            signal.pthread_kill(worker.ident, signal.SIGTERM)
            threading.Event().wait(0.01)
            return next(replies)
        return prompt(key, text, timeout_s, **kwargs)

    try:
        assert worker_ready.wait(1)
        monkeypatch.setattr(rig, "prompt", answer)
        result = flame(rig, path)
        assert result.verdict is Verdict.PASS
        assert any(check.name == "restore_attempt1" for check in result.checks)
        assert "SIGTERM received during restoration" in result.render()
        assert not load_record(path).last_state.power
        assert signal.getsignal(signal.SIGTERM) == saved
    finally:
        worker_stop.set()
        worker.join()


def test_worker_thread_cannot_arm_flame_test(learned):
    rig, path = learned
    with ThreadPoolExecutor(max_workers=1) as worker, pytest.raises(ValueError, match="main thread"):
        worker.submit(flame, rig, path).result()
    assert not rig.chip.transmitted
    assert not load_record(path).last_state.power

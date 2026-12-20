# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the daemon's safety loop with a fake clock and no network or hardware."""

import json
import os
import signal
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Condition, Event

import pytest

from smartfire import Features, FireplaceState
from smartfire_service.daemon import termination_signals
from smartfire_service.daemon.config import Connectivity, MaxRun, Settings
from smartfire_service.daemon.probe import ProbeMonitor
from smartfire_service.daemon.storage import Saved, Storage
from smartfire_service.protocol import Request

ACTOR = "local:test"


def action(supervisor, op, field=None, delta=0):
    return supervisor.request(Request(op, ACTOR, field, delta), 100)


def power_history(radio):
    return [state.power for _, state in radio.sends]


def test_back_to_back_on_and_immediate_step_are_all_sent(harness):
    clock, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    assert action(supervisor, "turn_on")["ok"]
    assert action(supervisor, "step", "flame", -1)["ok"]
    assert [(at, state.power, state.flame) for at, state in radio.sends] == [
        (clock(), True, 6),
        (clock(), True, 6),
        (clock(), True, 5),
    ]


def test_failed_first_on_leaves_no_state_or_new_deadline(harness):
    clock, radio, online, build = harness
    config = replace(Settings(), connectivity=Connectivity(window_s=300), max_run=MaxRun(enabled=True, max_run_s=900))
    supervisor = build(config=config)
    supervisor.start()
    radio.outcomes.append(False)
    failed = action(supervisor, "turn_on")
    assert failed["error"]["code"] == "send_failed"
    assert failed["status"]["state"] is None
    assert failed["status"]["age_s"] is None
    assert failed["status"]["last_action"]["result"] == "failed"
    assert failed["status"]["fault"] == "radio_fault"
    assert not supervisor.storage.state_path.exists()
    online[0] = False
    supervisor.tick()
    clock.advance(100_000)
    supervisor.tick()
    assert power_history(radio) == [True]
    assert action(supervisor, "step", "flame", -1)["error"]["code"] == "no_state"
    assert radio.opened == 2


def test_failed_step_preserves_last_state_and_does_not_retry_on(harness):
    clock, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    saved = supervisor.storage.state_path.read_bytes()
    clock.advance(10)
    radio.outcomes.extend([False])
    failed = action(supervisor, "step", "flame", -1)
    assert failed["error"]["code"] == "send_failed"
    assert failed["status"]["state"]["flame"] == 6
    assert failed["status"]["age_s"] == 10
    assert failed["status"]["last_action"]["result"] == "failed"
    assert supervisor.storage.state_path.read_bytes() == saved
    supervisor.tick()
    assert power_history(radio) == [True, True]
    assert action(supervisor, "step", "flame", -1)["status"]["state"]["flame"] == 5


def test_off_is_allowed_in_fault_and_repeats(harness):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    supervisor.radio_fault = True
    radio.outcomes.extend([False, True])
    off = action(supervisor, "off")
    assert off["ok"]
    assert off["status"]["state"] == {"power": False, "flame": 6, "light": 0, "fan": 0}
    assert radio.sends[-1][0] - radio.sends[-2][0] == pytest.approx(2.5)
    assert power_history(radio) == [True, False, False]
    supervisor.tick()
    assert radio.opened == 2
    assert action(supervisor, "get_state")["status"]["fault"] is None


def test_failed_explicit_off_keeps_last_state_and_stops_after_repeats(harness):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    radio.outcomes.extend([False, False])
    off = action(supervisor, "off")
    assert off["error"]["code"] == "off_failed"
    assert off["status"]["fault"] == "off_failed"
    assert off["status"]["last_action"]["result"] == "failed"
    assert off["status"]["state"]["power"] is True
    assert json.loads(supervisor.storage.state_path.read_text())["on"]
    supervisor.tick()
    assert power_history(radio) == [True, False, False]
    assert action(supervisor, "off")["ok"]
    assert action(supervisor, "get_state")["status"]["fault"] is None


@pytest.mark.parametrize("recover", [True, False])
def test_failsafe_off_retry_budget_is_bounded_and_ends_on_success(harness, recover):
    clock, radio, online, build = harness
    defaults = Settings()
    cfg = replace(defaults, connectivity=Connectivity(window_s=300), policy=replace(defaults.policy, off_retry_max=2))
    supervisor = build(config=cfg)
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    online[0] = False
    supervisor.tick()
    radio.outcomes.extend([False, False, recover, False, False, False])
    clock.advance(300)
    supervisor.tick()
    assert supervisor.last_action["actor"] == "failsafe:connectivity"
    assert supervisor.last_action["result"] == "failed"
    assert power_history(radio) == [True, False, False]
    for _ in range(5):
        clock.advance(60)
        supervisor.tick()
    assert power_history(radio) == [True] + [False] * (4 if recover else 6)
    assert supervisor.last_action["actor"] == "failsafe:off_retry"
    assert action(supervisor, "get_state")["status"]["state"]["power"] is not recover


@pytest.mark.parametrize("op", ["turn_on", "step", "off", "check_in"])
def test_new_command_cancels_pending_max_run_retry(harness, op):
    clock, radio, _, build = harness
    supervisor = build(config=replace(Settings(), max_run=MaxRun(enabled=True, max_run_s=900)))
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    radio.outcomes.extend([False, False])
    clock.advance(900)
    supervisor.tick()
    assert supervisor.last_action["actor"] == "failsafe:max_run"
    assert power_history(radio) == [True, False, False]

    result = action(supervisor, op, "flame", -1) if op == "step" else action(supervisor, op)
    assert result["ok"]
    assert (result["status"]["fault"] == "off_failed") == (op == "check_in")
    expected = [True, False, False] + {"turn_on": [True], "step": [True], "off": [False, False], "check_in": []}[op]
    for _ in range(3):
        clock.advance(1)
        supervisor.tick()
    assert power_history(radio) == expected
    if op in {"turn_on", "check_in"}:
        clock.advance(897)
        supervisor.tick()
        assert power_history(radio) == [*expected, False, False]
        assert supervisor.last_action["actor"] == "failsafe:max_run"


def test_connectivity_recovery_cancels_pending_off_retry(harness):
    clock, radio, online, build = harness
    config = replace(Settings(), connectivity=Connectivity(window_s=300, probe_interval_s=15))
    supervisor = build(config=config)
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    online[0] = False
    supervisor.tick()
    radio.outcomes.extend([False, False])
    clock.advance(300)
    supervisor.tick()
    assert power_history(radio) == [True, False, False]
    assert supervisor.last_action["actor"] == "failsafe:connectivity"

    online[0] = True
    clock.advance(15)
    supervisor.tick()
    supervisor.tick()
    assert power_history(radio) == [True, False, False]
    assert action(supervisor, "get_state")["status"]["state"]["power"] is True


def test_waiting_explicit_command_gets_a_turn_before_another_failsafe_batch(harness, monkeypatch):
    clock, radio, _, build = harness
    defaults = Settings()
    config = replace(
        defaults,
        max_run=MaxRun(enabled=True, max_run_s=900),
        policy=replace(defaults.policy, off_repeats=3, off_repeat_spacing_s=5),
    )
    waiting = Event()

    class ObservedCondition(Condition):
        def wait_for(self, predicate, timeout=None):
            if not predicate():
                waiting.set()
            return super().wait_for(predicate, timeout)

    monkeypatch.setattr("smartfire_service.daemon.supervisor.Condition", ObservedCondition)
    supervisor = build(config=config)
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    clock.advance(900)
    radio.outcomes.extend([False, False, False])
    with ThreadPoolExecutor(max_workers=1) as client:
        requests = []

        def request_during_batch(state):
            if not state.power and not requests:
                requests.append(client.submit(action, supervisor, "turn_on"))
                assert waiting.wait(2)

        radio.before_send = request_during_batch
        supervisor.tick()
        supervisor.tick()
        assert requests[0].result(timeout=2)["ok"]
    assert power_history(radio) == [True, False, False, False, True]


@pytest.mark.parametrize("next_guard", ["connectivity", "max_run"])
def test_exhausted_connectivity_retries_do_not_suppress_new_deadline(harness, next_guard):
    clock, radio, online, build = harness
    defaults = Settings()
    cfg = replace(
        defaults,
        connectivity=Connectivity(window_s=300, probe_interval_s=15),
        max_run=MaxRun(enabled=next_guard == "max_run", max_run_s=900),
        policy=replace(defaults.policy, off_retry_max=1),
    )
    supervisor = build(config=cfg)
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    online[0] = False
    supervisor.tick()
    radio.outcomes.extend([False] * 4)
    clock.advance(300)
    supervisor.tick()
    supervisor.tick()
    supervisor.tick()
    assert power_history(radio) == [True, False, False, False, False]

    if next_guard == "connectivity":
        online[0] = True
        clock.advance(15)
        supervisor.tick()
        online[0] = False
        clock.advance(15)
        supervisor.tick()
        clock.advance(300)
    else:
        clock.advance(600)
    supervisor.tick()
    assert supervisor.last_action["actor"] == f"failsafe:{next_guard}"
    assert power_history(radio) == [True] + [False] * 6


@pytest.mark.parametrize("down_first", [True, False])
def test_connectivity_times_from_later_of_first_down_and_on(harness, down_first):
    clock, radio, online, build = harness
    cfg = replace(Settings(), connectivity=Connectivity(window_s=300, probe_interval_s=15))
    supervisor = build(config=cfg)
    supervisor.start()
    if not down_first:
        assert action(supervisor, "turn_on")["ok"]
        clock.advance(100)
    online[0] = False
    supervisor.tick()
    if down_first:
        clock.advance(400)
        supervisor.tick()
        assert radio.sends == []
        assert action(supervisor, "turn_on")["ok"]
    clock.advance(299)
    supervisor.tick()
    assert action(supervisor, "get_state")["status"]["failsafe"]["connectivity"]["off_in_s"] == 1
    assert power_history(radio) == [True]
    clock.advance(1)
    supervisor.tick()
    assert power_history(radio) == [True, False, False]
    assert supervisor.last_action["actor"] == "failsafe:connectivity"


def test_probe_success_resets_down_window(harness):
    clock, radio, online, build = harness
    cfg = replace(Settings(), connectivity=Connectivity(window_s=300, probe_interval_s=15))
    supervisor = build(config=cfg)
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    online[0] = False
    supervisor.tick()
    clock.advance(150)
    online[0] = True
    supervisor.tick()
    assert supervisor.network.first_down_at is None
    clock.advance(15)
    online[0] = False
    supervisor.tick()
    clock.advance(299)
    supervisor.tick()
    assert power_history(radio) == [True]
    clock.advance(1)
    supervisor.tick()
    assert power_history(radio) == [True, False, False]


def test_connectivity_disabled_warns_and_never_sends_off(harness, caplog):
    clock, radio, online, build = harness
    cfg = replace(Settings(), connectivity=Connectivity(enabled=False, window_s=300))
    supervisor = build(config=cfg)
    supervisor.start()
    assert "connectivity fail-safe is disabled" in caplog.text
    assert action(supervisor, "turn_on")["ok"]
    online[0] = False
    clock.advance(100_000)
    supervisor.tick()
    assert power_history(radio) == [True]
    assert action(supervisor, "get_state")["status"]["failsafe"]["connectivity"] == {
        "enabled": False,
        "online": None,
        "down_for_s": None,
        "off_in_s": None,
        "window_s": 300,
    }


def test_hung_probe_releases_next_round_and_late_success_is_ignored(harness):
    clock, *_ = harness
    background = []
    monitor = ProbeMonitor(
        Connectivity(probe_interval_s=15, probe_timeout_s=2, hosts=(("127.0.0.1", 443),)),
        clock,
        lambda _: True,
        launch=background.append,
    )
    monitor.tick(clock())
    clock.advance(2)
    monitor.tick(clock())
    assert monitor.online is False
    assert monitor.first_down_at == clock()
    clock.advance(13)
    monitor.tick(clock())
    assert len(background) == 2
    background.pop(0)()
    monitor.tick(clock())
    assert monitor.online is False
    background.pop()()
    monitor.tick(clock())
    assert monitor.online is True
    assert monitor.first_down_at is None


def test_probe_errors_keep_first_outage_time_until_a_successful_sample(harness):
    clock, *_ = harness
    outcomes = iter([RuntimeError("probe worker failed"), False, True])

    def probe(config):
        outcome = next(outcomes)
        if isinstance(outcome, RuntimeError):
            raise outcome
        return outcome

    monitor = ProbeMonitor(Connectivity(probe_interval_s=15), clock, probe, launch=lambda target: target())
    assert monitor.online is None and monitor.first_down_at is None
    began = clock()
    monitor.tick(began)
    assert monitor.online is False and monitor.first_down_at == began
    clock.advance(15)
    monitor.tick(clock())
    assert monitor.online is False and monitor.first_down_at == began
    clock.advance(15)
    monitor.tick(clock())
    assert monitor.online is True and monitor.first_down_at is None


def test_failed_step_keeps_current_failsafe_retry_for_the_next_tick(harness):
    clock, radio, _, build = harness
    supervisor = build(config=replace(Settings(), max_run=MaxRun(enabled=True, max_run_s=900)))
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    radio.outcomes.extend([False, False, False])
    clock.advance(900)
    supervisor.tick()
    assert supervisor.last_action["actor"] == "failsafe:max_run"
    assert power_history(radio) == [True, False, False]

    result = action(supervisor, "step", "flame", -1)
    assert result["error"]["code"] == "send_failed"
    assert power_history(radio) == [True, False, False, True]
    supervisor.tick()
    assert supervisor.last_action["actor"] == "failsafe:off_retry"
    assert power_history(radio) == [True, False, False, True, False, False]


@pytest.mark.parametrize("enabled", [True, False])
def test_optional_max_run_and_check_in(harness, enabled):
    clock, radio, _, build = harness
    config = replace(Settings(), max_run=MaxRun(enabled, max_run_s=900)) if enabled else Settings()
    supervisor = build(config=config)
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    clock.advance(800)
    supervisor.tick()
    assert action(supervisor, "check_in")["ok"]
    clock.advance(899)
    supervisor.tick()
    assert power_history(radio) == [True]
    assert action(supervisor, "get_state")["status"]["failsafe"]["max_run"]["off_in_s"] == (1 if enabled else None)
    clock.advance(1)
    supervisor.tick()
    assert power_history(radio) == ([True, False, False] if enabled else [True])
    if enabled:
        assert supervisor.last_action["actor"] == "failsafe:max_run"


@pytest.mark.parametrize("previous", ["on", "off", "corrupt", "missing"])
def test_restart_loads_last_command_without_transmitting(harness, tmp_path, caplog, previous):
    clock, radio, _, build = harness
    storage = Storage(tmp_path)
    now = datetime.now(UTC)
    if previous == "corrupt":
        storage.state_path.write_text("{")
    elif previous in {"on", "off"}:
        storage.save(
            Saved(FireplaceState(power=previous == "on", flame=3, fan=4), (now - timedelta(hours=1)).isoformat()),
            now.isoformat(),
        )
    supervisor = build(features=Features(fan=False))
    supervisor.start()
    status = action(supervisor, "get_state")["status"]
    assert radio.sends == []
    assert supervisor.last_action is None
    assert ("could not read saved fireplace state" in caplog.text) == (previous == "corrupt")
    if previous in {"on", "off"}:
        assert supervisor.tracked.state.fan == 4
        assert status["state"] == {"power": previous == "on", "flame": 3, "light": 0}
        assert status["age_s"] == pytest.approx(3600, abs=1)
        clock.advance(10)
        assert action(supervisor, "get_state")["status"]["age_s"] == pytest.approx(status["age_s"] + 10)
        if previous == "on":
            assert action(supervisor, "step", "flame", -1)["ok"]
            assert radio.sends[0][1].fan == 0
    else:
        assert status["state"] is None
        assert status["age_s"] is None


@pytest.mark.parametrize("invalid", ["version", "mode", "special_mode", "flame", "thermostat", "on_flag"])
def test_restart_rejects_unusable_saved_state(harness, tmp_path, caplog, invalid):
    _, radio, _, build = harness
    stamp = "2026-12-19T00:00:00Z"
    storage = Storage(tmp_path)
    storage.save(Saved(FireplaceState(power=True, flame=4), stamp), stamp)
    path = storage.state_path
    payload = json.loads(path.read_text())
    if invalid == "version":
        payload.update(v=1, confidence="commanded")
    elif invalid in {"mode", "special_mode"}:
        path.chmod(0o640 if invalid == "mode" else 0o1600)
    elif invalid == "on_flag":
        payload["on"] = False
    else:
        payload["state"].update({invalid: 0 if invalid == "flame" else True})
    path.write_text(json.dumps(payload))
    supervisor = build()
    supervisor.start()
    assert supervisor.tracked.state is None
    assert supervisor.tracked.on_at is None
    assert "could not read saved fireplace state" in caplog.text
    assert radio.sends == []


def test_persisted_on_arms_connectivity_without_automatic_on(harness):
    clock, radio, online, build = harness
    settings = replace(Settings(), connectivity=Connectivity(window_s=300))
    initial = build(config=settings)
    initial.start()
    assert action(initial, "turn_on")["ok"]
    initial.stop()
    clock.advance(7200)
    online[0] = False

    restarted = build(config=settings)
    restarted.start()
    restarted.tick()
    assert power_history(radio) == [True]
    clock.advance(299)
    restarted.tick()
    assert action(restarted, "get_state")["status"]["failsafe"]["connectivity"]["off_in_s"] == 1
    assert action(restarted, "check_in")["ok"]
    assert power_history(radio) == [True]
    clock.advance(1)
    restarted.tick()
    assert restarted.last_action["actor"] == "failsafe:connectivity"
    assert power_history(radio) == [True, False, False]
    restarted.stop()
    assert power_history(radio) == [True, False, False]


def test_sigterm_while_on_only_persists_and_releases_radio(harness):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    with termination_signals(supervisor):
        os.kill(os.getpid(), signal.SIGTERM)
        assert action(supervisor, "turn_on")["error"]["code"] == "stopping"
        supervisor.tick()
        supervisor.stop()
    assert power_history(radio) == [True]
    assert radio.closed == 1
    assert json.loads(supervisor.storage.state_path.read_text())["on"]
    audit = [json.loads(line) for line in supervisor.storage.audit_path.read_text().splitlines()]
    assert [entry["tx"]["sent"] for entry in audit if entry["tx"] is not None] == [True]


def test_stop_cancels_pending_off_repeats(harness):
    clock, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]

    def wait_and_terminate(seconds):
        clock.advance(seconds)
        os.kill(os.getpid(), signal.SIGTERM)

    supervisor.sleep = wait_and_terminate
    with termination_signals(supervisor):
        assert action(supervisor, "off")["ok"]
        supervisor.stop()
    assert power_history(radio) == [True, False]
    assert not json.loads(supervisor.storage.state_path.read_text())["on"]


def test_self_test_fault_is_displayed_and_commands_still_attempted(harness):
    clock, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    radio.healthy = False
    clock.advance(600)
    supervisor.tick()
    on = action(supervisor, "turn_on")
    assert on["ok"]
    assert on["status"]["fault"] == "radio_fault"
    assert action(supervisor, "step", "fan", 1)["ok"]
    assert action(supervisor, "off")["ok"]
    assert power_history(radio) == [True, True, False, False]
    radio.healthy = True
    supervisor.tick()
    assert radio.opened == 2
    assert action(supervisor, "get_state")["status"]["fault"] is None
    audit = [json.loads(line) for line in supervisor.storage.audit_path.read_text().splitlines()]
    health = [(line["actor"], line["decision"]) for line in audit if line["op"] == "self_test"]
    assert health == [("daemon", "radio_fault"), ("daemon", "radio_recovered")]
    assert power_history(radio) == [True, True, False, False]


def test_storage_failure_does_not_gate_commands_and_stop_retries_persistence(harness, monkeypatch):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()

    def fail(*args):
        raise OSError("test state storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(supervisor.storage, "save", fail)
        on = action(supervisor, "turn_on")
        assert on["ok"]
        assert on["status"]["fault"] == "storage_fault"
        assert not supervisor.storage.state_path.exists()
    supervisor.stop()
    assert power_history(radio) == [True]
    assert json.loads(supervisor.storage.state_path.read_text())["on"]
    assert stat.S_IMODE(supervisor.storage.state_path.stat().st_mode) == 0o600


def test_audit_failure_logs_request_before_send_and_result_after(harness, monkeypatch, caplog):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    caplog.set_level("INFO")

    def fail(_entry):
        raise OSError("test audit unavailable")

    def assert_logged_before_send(_state):
        assert "authorized command op=turn_on args={} actor=local:test peer_uid=100" in caplog.text
        assert "command audit fallback" not in caplog.text

    radio.before_send = assert_logged_before_send
    monkeypatch.setattr(supervisor.storage, "audit", fail)
    on = action(supervisor, "turn_on")
    assert on["ok"]
    assert on["status"]["fault"] == "storage_fault"
    assert "decision=accepted result=sent" in caplog.text


def test_save_after_directory_fsync_failure_replaces_even_if_state_matches_old_snapshot(harness, monkeypatch):
    _, _, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    fsync = os.fsync

    def fail_directory_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("test directory sync unavailable")
        fsync(fd)

    # Use one OFF burst so a successful repeat cannot mask the simulated write failure.
    supervisor.policy = replace(supervisor.policy, off_repeats=1)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_directory_fsync)
        result = action(supervisor, "off")
        assert result["ok"]
        assert result["status"]["fault"] == "storage_fault"
        assert not json.loads(supervisor.storage.state_path.read_text())["on"]

    result = action(supervisor, "turn_on")
    assert result["ok"]
    assert result["status"]["fault"] is None
    assert json.loads(supervisor.storage.state_path.read_text())["on"]


def test_state_writes_only_on_snapshot_changes(harness):
    clock, _, _, build = harness
    supervisor = build()
    supervisor.start()
    assert action(supervisor, "turn_on")["ok"]
    path = supervisor.storage.state_path
    inode = path.stat().st_ino
    for op in ("get_state", "check_in", "turn_on"):
        assert action(supervisor, op)["ok"]
    assert path.stat().st_ino == inode
    clock.advance(4)
    assert action(supervisor, "step", "flame", -1)["ok"]
    assert path.stat().st_ino != inode


@pytest.mark.parametrize("op", ["step", "check_in", "turn_on"])
@pytest.mark.parametrize("guard", ["connectivity", "max_run"])
def test_due_guard_runs_before_ignition_adjustment_or_check_in(harness, op, guard):
    clock, radio, online, build = harness
    settings = Settings()
    if guard == "connectivity":
        settings = replace(settings, connectivity=Connectivity(window_s=300))
        online[0] = False
        window = 300
    else:
        settings = replace(settings, max_run=MaxRun(enabled=True, max_run_s=900))
        window = 900
    supervisor = build(config=settings)
    supervisor.start()
    supervisor.tick()
    assert action(supervisor, "turn_on")["ok"]
    clock.advance(window)
    # A command can win the supervisor lock before the next scheduled tick.
    if op == "step":
        result = action(supervisor, op, "flame", -1)
        assert result["error"]["code"] == "not_on"
    else:
        result = action(supervisor, op)
    assert result["ok"] == (op != "step")
    assert power_history(radio) == ([True, False, False, True] if op == "turn_on" else [True, False, False])
    assert result["status"]["state"]["power"] == (op == "turn_on")
    audit = [json.loads(line) for line in supervisor.storage.audit_path.read_text().splitlines()]
    assert audit[-2]["actor"] == f"failsafe:{guard}"
    assert audit[-1]["op"] == op

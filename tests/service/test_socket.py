# SPDX-License-Identifier: GPL-3.0-or-later
"""Local socket, peer credentials, strict schema, and profile isolation."""

import json
import os
import socket
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from smartfire import Config, Fireplace
from smartfire_service import daemon
from smartfire_service.ctl import exchange
from smartfire_service.ctl import main as ctl
from smartfire_service.daemon import server, simulation_record
from smartfire_service.daemon.config import Settings, load_configuration, load_settings
from smartfire_service.daemon.probe import ProbeMonitor
from smartfire_service.daemon.storage import Storage
from smartfire_service.daemon.supervisor import Supervisor
from smartfire_service.local_socket import remove_stale_socket
from smartfire_service.protocol import LINE_LIMIT, BadRequest, Request, encode_line, parse_request

ACTOR = "local:socket-test"
GOOD = Request("get_state", ACTOR).encode()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"field": "fan"}, "step takes field and delta"),
        ({"field": "fan", "delta": -1, "extra": 0}, "step takes field and delta"),
        ({"field": "front", "delta": 1}, "step needs flame, light or fan, and delta -1 or 1"),
        ({"field": "light", "delta": True}, "step needs flame, light or fan, and delta -1 or 1"),
        ({"field": "flame", "delta": 2}, "step needs flame, light or fan, and delta -1 or 1"),
    ],
)
def test_step_parser_preserves_errors_for_invalid_arguments(args, message):
    with pytest.raises(BadRequest) as error:
        parse_request(encode_line({"v": 1, "op": "step", "actor": ACTOR, "args": args}))
    assert str(error.value) == message


@pytest.mark.parametrize("field", ["flame", "light", "fan"])
@pytest.mark.parametrize("delta", [-1, 1])
def test_step_parser_round_trips_all_supported_fields_and_directions(field, delta):
    request = Request("step", ACTOR, field, delta)
    assert parse_request(request.encode()) == request


@pytest.mark.parametrize(
    "payload",
    [
        b"{bogus}\n",
        b'{"v":1,"op":"get_state","actor":"x","actor":"y"}\n',
        b'{"v":1,"op":"step","actor":"x","args":{"field":"fan","delta":NaN}}\n',
        b'{"v":1,"op":"get_state","actor":"x","args":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}\n",
        b"\xff\n",
        encode_line({"v": 1, "op": "get_state", "actor": "x", "unknown": 0}),
        encode_line({"v": True, "op": "get_state", "actor": "x"}),
        encode_line({"v": 1.0, "op": "get_state", "actor": "x"}),
        encode_line({"v": 1, "op": "unsupported", "actor": "x"}),
        encode_line({"v": 1, "op": "get_state", "actor": "x", "args": None}),
        encode_line({"v": 1, "op": "get_state", "actor": "x", "args": {"field": "fan"}}),
        encode_line({"v": 1, "op": "get_state", "actor": ""}),
        encode_line({"v": 1, "op": "get_state", "actor": "x\n"}),
        encode_line({"v": 1, "op": "get_state", "actor": "x" * 129}),
        encode_line({"v": 1, "op": "step", "actor": "x", "args": {"field": "fan", "delta": True}}),
        encode_line({"v": 1, "op": "step", "actor": "x", "args": {"field": "front", "delta": 1}}),
        encode_line({"v": 1, "op": "step", "actor": "x", "args": {"field": "fan", "delta": 2}}),
        encode_line({"v": 1, "op": "step", "actor": "x", "args": {"field": "fan", "delta": 1, "extra": 0}}),
        encode_line({"v": 1, "op": "step", "actor": "x", "args": {"field": "fan"}}),
    ],
)
def test_invalid_lines_are_rejected_and_same_connection_keeps_serving(harness, payload):
    _, radio, _, build = harness
    supervisor = build()
    path = supervisor.settings.paths.socket
    with (
        server.command_socket(path, supervisor, simulate=True) as listener,
        server.serve(listener),
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
    ):
        client.settimeout(1)
        client.connect(str(path))
        client.sendall(payload + GOOD)
        with client.makefile("rb") as stream:
            rejection, success = (json.loads(stream.readline()) for _ in range(2))
    assert rejection["error"]["code"] == "bad_request"
    assert rejection["status"]["state"] is None
    assert success["ok"]
    assert radio.sends == []
    audit = [json.loads(line) for line in supervisor.storage.audit_path.read_text().splitlines()]
    assert [entry["decision"] for entry in audit] == ["bad_request"]


def test_line_size_boundary_and_oversize_close_only_one_connection(harness):
    _, _, _, build = harness
    supervisor = build()
    path = supervisor.settings.paths.socket
    with server.command_socket(path, supervisor, simulate=True) as listener, server.serve(listener):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(path))
            client.sendall(GOOD[:-1].ljust(LINE_LIMIT - 1) + b"\n")
            client.sendall(GOOD[:-1].ljust(LINE_LIMIT) + b"\n")
            with client.makefile("rb") as stream:
                assert json.loads(stream.readline())["ok"]
                assert json.loads(stream.readline())["error"]["code"] == "bad_request"
                assert stream.readline() == b""
        assert exchange(str(path), Request("get_state", ACTOR))["ok"]


def test_socket_status_matches_protocol_and_modes(harness):
    _, _, _, build = harness
    supervisor = build()
    supervisor.start()
    supervisor.tick()
    path = supervisor.settings.paths.socket
    with server.command_socket(path, supervisor, simulate=True) as listener, server.serve(listener):
        assert stat.S_IMODE(path.stat().st_mode) == 0o660
        initial = exchange(str(path), Request("get_state", ACTOR))
        on = exchange(str(path), Request("turn_on", ACTOR))
        status = exchange(str(path), Request("get_state", ACTOR))["status"]
    assert set(initial) == {"v", "ok", "error", "status"}
    assert set(status) == {
        "state",
        "age_s",
        "allowed",
        "failsafe",
        "fault",
        "last_action",
        "features",
        "daemon",
    }
    assert initial["status"]["state"] is None
    assert initial["status"]["last_action"] is None
    assert on["ok"]
    assert status["state"] == {"power": True, "flame": 6, "light": 0, "fan": 0}
    assert status["age_s"] == 0
    assert status["fault"] is None
    assert status["allowed"] == {
        "turn_on": True,
        "off": True,
        "check_in": True,
        "step": {
            "flame": {"up": False, "down": True},
            "light": {"up": True, "down": False},
            "fan": {"up": True, "down": False},
        },
    }
    assert status["failsafe"] == {
        "connectivity": {"enabled": True, "online": True, "down_for_s": None, "off_in_s": None, "window_s": 1800},
        "max_run": {"enabled": False, "off_in_s": None},
    }
    assert status["last_action"]["op"] == "turn_on"
    assert status["last_action"]["actor"] == ACTOR
    assert status["last_action"]["result"] == "sent"
    assert status["features"] == {"light": True, "fan": True, "front": False, "aux": False}
    assert status["daemon"]["version"] == "0.1.0"
    assert not path.exists()


@pytest.mark.parametrize(
    ("uid", "gid", "primary", "memberships", "group", "expected"),
    [
        (0, 22, 30, [], 44, True),
        (100, 22, 30, [], 44, True),
        (200, 44, 30, [], 44, True),
        (200, 22, 44, [44], 44, True),
        (200, 22, 30, [30, 44], 44, True),
        (200, 22, 30, [30], 44, False),
        (200, 22, 30, [], None, False),
    ],
)
def test_linux_peer_check(monkeypatch, uid, gid, primary, memberships, group, expected):
    monkeypatch.setattr(server, "PEER_OPTION", 17)
    monkeypatch.setattr(server.os, "geteuid", lambda: 100)
    monkeypatch.setattr(server.pwd, "getpwuid", lambda key: SimpleNamespace(pw_name="test", pw_gid=primary))
    monkeypatch.setattr(server.os, "getgrouplist", lambda user, base: memberships)
    connection = Mock()
    connection.getsockopt.return_value = server.CREDENTIALS.pack(1, uid, gid)
    peer = server.peer_credentials(connection)
    assert peer == (uid, gid)
    assert server.check_peer(peer, group) is expected


def test_missing_peer_credentials_are_logged_once(harness, monkeypatch, caplog):
    _, _, _, build = harness
    supervisor = build()
    path = supervisor.settings.paths.socket
    monkeypatch.setattr(server, "PEER_OPTION", None)
    with server.command_socket(path, supervisor, simulate=True) as listener, server.serve(listener):
        for _ in range(2):
            assert exchange(str(path), Request("get_state", ACTOR))["ok"]
    assert not supervisor.storage.audit_path.exists()
    assert caplog.text.count("peer credentials unavailable") == 1


@pytest.mark.skipif(server.PEER_OPTION is None, reason="SO_PEERCRED is Linux-specific")
def test_peer_check_uses_real_credentials():
    left, right = socket.socketpair()
    with left, right:
        peer = server.peer_credentials(left)
        assert peer is not None and peer[0] == os.geteuid()
        assert server.check_peer(peer, None)


def test_forbidden_peer_cannot_read_status_or_drive_radio(harness, monkeypatch):
    _, radio, _, build = harness
    supervisor = build()
    path = supervisor.settings.paths.socket
    monkeypatch.setattr(server, "peer_credentials", lambda connection: (200, 0))
    monkeypatch.setattr(server, "check_peer", lambda peer, group: False)
    with (
        server.command_socket(path, supervisor, simulate=True) as listener,
        server.serve(listener),
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
    ):
        client.settimeout(1)
        client.connect(str(path))
        with client.makefile("rb") as stream:
            result = json.loads(stream.readline())
            assert stream.readline() == b""
    assert result["error"]["code"] == "forbidden"
    assert result["status"] == {}
    assert radio.sends == []
    audit = json.loads(supervisor.storage.audit_path.read_text())
    assert (audit["decision"], audit["peer_uid"]) == ("forbidden", 200)


def test_local_off_has_room_when_another_uid_holds_its_connection_limit(harness, monkeypatch):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    path = str(supervisor.settings.paths.socket)
    limit = server.CommandServer.request_queue_size // 2
    peers = iter([(200, 0)] * (limit + 1) + [(100, 0)])
    monkeypatch.setattr(server, "peer_credentials", lambda connection: next(peers))
    monkeypatch.setattr(server, "check_peer", lambda peer, group: True)
    with (
        server.command_socket(supervisor.settings.paths.socket, supervisor, simulate=True) as listener,
        server.serve(listener),
        ExitStack() as clients,
    ):
        for _ in range(limit):
            client = clients.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            client.settimeout(1)
            client.connect(path)
            client.sendall(GOOD)
            with client.makefile("rb") as stream:
                assert json.loads(stream.readline())["ok"]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as excess:
            excess.settimeout(1)
            excess.connect(path)
            assert excess.recv(1) == b""
        assert exchange(path, Request("off", ACTOR))["ok"]
    assert [state.power for _, state in radio.sends] == [False, False]


def test_concurrent_requests_are_checked_against_updated_state(harness):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    assert supervisor.request(Request("turn_on", ACTOR), 100)["ok"]
    path = supervisor.settings.paths.socket
    with (
        server.command_socket(path, supervisor, simulate=True) as listener,
        server.serve(listener),
        ThreadPoolExecutor(max_workers=2) as clients,
    ):
        pending = [clients.submit(exchange, str(path), Request("step", ACTOR, "flame", -1)) for _ in range(2)]
        results = [item.result(timeout=2) for item in pending]
    assert all(result["ok"] for result in results)
    assert [state.flame for _, state in radio.sends] == [6, 5, 4]


def test_on_then_off_queued_behind_an_off_batch_keeps_off_last(harness, monkeypatch):
    _, radio, _, build = harness
    supervisor = build()
    supervisor.start()
    path = supervisor.settings.paths.socket
    repeating, release = Event(), Event()
    on_queued, off_queued = Event(), Event()
    sleep = supervisor.sleep

    def pause_repeat(seconds):
        repeating.set()
        assert release.wait(2)
        sleep(seconds)

    supervisor.sleep = pause_repeat
    with (
        server.command_socket(path, supervisor, simulate=True) as listener,
        server.serve(listener),
        ThreadPoolExecutor(max_workers=3) as clients,
    ):
        submit = listener.commands.submit

        def signal_queued(function, line, uid):
            pending = submit(function, line, uid)
            if line is not None:
                actor = json.loads(line)["actor"]
                if actor == "local:queued-on":
                    on_queued.set()
                if actor == "local:queued-off":
                    off_queued.set()
            return pending

        monkeypatch.setattr(listener.commands, "submit", signal_queued)
        try:
            first = clients.submit(exchange, str(path), Request("off", ACTOR))
            assert repeating.wait(2)
            on = clients.submit(exchange, str(path), Request("turn_on", "local:queued-on"))
            assert on_queued.wait(2)
            off = clients.submit(exchange, str(path), Request("off", "local:queued-off"))
            assert off_queued.wait(2)
        finally:
            release.set()
        assert first.result(timeout=2)["ok"]
        assert on.result(timeout=2)["status"]["state"]["power"]
        result = off.result(timeout=2)
        assert result["ok"] and result["status"]["state"]["power"] is False
    assert [state.power for _, state in radio.sends] == [False, False, True, False, False]


def test_socket_cleanup_preserves_live_endpoint_and_replaces_stale_socket(harness):
    _, _, _, build = harness
    supervisor = build()
    path = supervisor.settings.paths.socket
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as active:
        active.bind(str(path))
        active.listen()
        with pytest.raises(OSError, match="in use"), server.command_socket(path, supervisor, simulate=True):
            pytest.fail("live socket replaced")
        assert path.exists()
    with server.command_socket(path, supervisor, simulate=True):
        assert path.exists()
    assert not path.exists()
    path.write_text("keep")
    with pytest.raises(OSError, match="occupied"), server.command_socket(path, supervisor, simulate=True):
        pytest.fail("regular file replaced")
    assert path.read_text() == "keep"


@pytest.mark.parametrize("label", ["command", "web"])
def test_stale_socket_cleanup_refuses_socket_owned_by_another_user(short_socket, monkeypatch, label):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(short_socket))
    monkeypatch.setattr("smartfire_service.local_socket.os.geteuid", lambda: short_socket.stat().st_uid + 1)

    with pytest.raises(OSError) as error:
        remove_stale_socket(short_socket, label=label)
    assert str(error.value) == f"{label} socket path is occupied"
    assert short_socket.is_socket()


@pytest.mark.parametrize("occupied", [False, True])
def test_simulated_daemon_runs_watchdog_and_closes_radio_on_exit(harness, tmp_path, monkeypatch, occupied):
    _, radio, _, build = harness
    supervisor = build()
    path = supervisor.settings.paths.socket
    config_path = tmp_path / "missing.toml"
    notifications = []
    if occupied:
        path.write_text("keep")

    def notify(message):
        notifications.append(message)
        if message == "WATCHDOG=1":
            supervisor.stopping = True

    monkeypatch.setattr(daemon, "Supervisor", lambda *args, **kwargs: supervisor)
    monkeypatch.setattr(daemon, "notify", notify)
    code = daemon.main(
        ["--simulate", "--socket", str(path), "--state-dir", str(tmp_path), "--config", str(config_path)]
    )

    assert radio.opened == radio.closed == 1
    assert radio.sends == []
    if occupied:
        assert code == 1 and notifications == []
        assert path.read_text() == "keep"
    else:
        assert code == 0 and notifications == ["READY=1", "WATCHDOG=1"]
        assert not path.exists()


def test_all_ops_use_simulated_radio_without_leaking_profile(tmp_path, harness, short_socket):
    clock, _, _, _ = harness
    paths = replace(Settings().paths, state_dir=tmp_path, socket=short_socket)
    cfg = replace(Settings(), paths=paths)
    profile = simulation_record()
    config = Config()
    network = ProbeMonitor(cfg.connectivity, clock, lambda _: True, launch=lambda target: target())
    supervisor = Supervisor(
        cfg,
        config.features,
        lambda: Fireplace.open(config, profile, simulate=True),
        network,
        clock=clock,
        sleep=clock.advance,
    )
    supervisor.start()
    collected = []
    try:
        with server.command_socket(paths.socket, supervisor, simulate=True) as listener, server.serve(listener):
            for request in (
                Request("get_state", ACTOR),
                Request("turn_on", ACTOR),
                Request("step", ACTOR, "flame", -1),
                Request("check_in", ACTOR),
                Request("off", ACTOR),
            ):
                payload = exchange(str(paths.socket), request)
                assert payload["ok"], payload
                collected.append(payload)
    finally:
        supervisor.stop()

    storage = Storage(tmp_path)
    audit = [json.loads(line) for line in storage.audit_path.read_text().splitlines()]
    assert [entry["op"] for entry in audit] == ["turn_on", "step", "check_in", "off"]
    assert [entry["tx"]["sent"] for entry in audit if entry["tx"] is not None] == [True, True, True]
    state = json.loads(storage.state_path.read_text())
    assert set(state) == {"v", "state", "on", "updated_at", "commanded_at"}
    assert state["v"] == 2
    assert collected[-1]["status"]["state"]["flame"] == 5
    combined = json.dumps([*collected, *audit, state]).lower()
    assert f"{profile.profile.serial:06x}" not in combined
    assert str(profile.profile.serial) not in combined
    assert str(profile.frequency_hz) not in combined
    for key in ("serial", "profile", "frequency_hz", "c1", "d1", "c2", "d2", "raw", "tx_power_dbm"):
        assert f'"{key}"' not in combined
    for key in ("c1", "d1", "c2", "d2"):
        assert json.dumps(profile.profile.to_dict()[key]).lower() not in combined
    assert stat.S_IMODE(storage.state_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(storage.audit_path.stat().st_mode) == 0o640


def test_cli_refusal_and_connection_exit_codes(harness, capsys):
    _, _, _, build = harness
    supervisor = build()
    supervisor.start()
    path = str(supervisor.settings.paths.socket)
    assert ctl(["--socket", path, "state"]) == 2
    capsys.readouterr()
    with (
        server.command_socket(supervisor.settings.paths.socket, supervisor, simulate=True) as listener,
        server.serve(listener),
    ):
        assert ctl(["--socket", path, "step", "flame", "down"]) == 1
        assert ctl(["--socket", path, "on"]) == 0
        assert ctl(["--socket", path, "step", "flame", "down"]) == 0
        assert ctl(["--socket", path, "off"]) == 0
    captured = capsys.readouterr()
    assert "ON flame=6" in captured.out
    assert "ON flame=5" in captured.out
    assert "OFF flame=5" in captured.out
    assert captured.err == "no_state\n"
    with pytest.raises(SystemExit) as exc:
        ctl(["--socket", path, "on", "--yes"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "source",
    [
        "unknown = 1",
        "[paths]\nprofile = false",
        "[policy]\nfoo = 2",
        "[policy]\nignition_min_interval_s = 90",
        "[policy]\noff_repeats = 2.0",
        "[policy]\nmin_command_interval_s = 4",
        "[policy]\nadjust_max_age_s = 43200",
        "[policy]\noff_repeat_spacing_s = nan",
        "[policy]\noff_repeat_spacing_s = 1.9",
        "[policy]\noff_repeat_spacing_s = 5.1",
        "[failsafe.connectivity]\nenabled = 1",
        "[failsafe.connectivity]\nhosts = []",
        '[failsafe.connectivity]\nhosts = ["example.test:443"]',
        '[failsafe.connectivity]\nhosts = ["127.0.0.1:65536"]',
        '[failsafe.connectivity]\nhosts = ["127.0.0.1: 443"]',
        "[failsafe.max_run]\nmax_run_s = 899",
        "[radio]\nself_test_interval_s = 3601",
    ],
)
def test_invalid_configuration_is_rejected(tmp_path, source):
    path = tmp_path / "settings.toml"
    path.write_text(source)
    with pytest.raises(ValueError):
        load_settings(path)


def test_config_defaults_and_supported_overrides(tmp_path):
    path = tmp_path / "settings.toml"
    assert load_settings(path) == Settings()
    path.write_text(
        '[paths]\nsocket = "alternate.sock"\n[policy]\noff_repeat_spacing_s = 5\n'
        '[failsafe.connectivity]\nhosts = ["[::1]:443", "127.0.0.1:80"]\n'
        "[failsafe.max_run]\nenabled = true\n[radio]\nself_test_interval_s = 60\n"
    )
    result = load_settings(path)
    assert result.connectivity.hosts == (("::1", 443), ("127.0.0.1", 80))
    assert result.policy.off_repeat_spacing_s == 5
    assert result.max_run.enabled
    assert result.radio.self_test_interval_s == 60


@pytest.mark.parametrize("key", ["turn_on_light", "turn_on_fan"])
@pytest.mark.parametrize("value", ["-1", "7", "4.0", "true", "false", '"4"'])
def test_turn_on_level_must_be_an_integer_in_range(tmp_path, key, value):
    path = tmp_path / "radiod.toml"
    path.write_text(f"[policy]\n{key} = {value}\n")
    with pytest.raises(ValueError, match=key):
        load_settings(path)


def test_turn_on_levels_load_at_both_bounds(tmp_path):
    path = tmp_path / "radiod.toml"
    assert load_settings(path).policy.turn_on_light is None
    assert load_settings(path).policy.turn_on_fan is None
    path.write_text("[policy]\nturn_on_light = 6\nturn_on_fan = 0\n")
    policy = load_settings(path).policy
    assert policy.turn_on_light == 6
    assert policy.turn_on_fan == 0


@pytest.mark.parametrize("feature", ["light", "fan"])
@pytest.mark.parametrize("level", [0, 4])
def test_turn_on_level_requires_enabled_feature_at_load(tmp_path, feature, level):
    driver_path = tmp_path / "config.toml"
    driver_path.write_text(f"[features]\n{feature} = false\n")
    path = tmp_path / "radiod.toml"
    source = f'[paths]\nradio_config = "{driver_path.as_posix()}"\n'
    path.write_text(source)
    _, config = load_configuration(path)
    assert getattr(config.features, feature) is False

    key = f"turn_on_{feature}"
    path.write_text(f"{source}[policy]\n{key} = {level}\n")
    with pytest.raises(ValueError, match=rf"policy\.{key} requires features\.{feature}"):
        load_configuration(path)

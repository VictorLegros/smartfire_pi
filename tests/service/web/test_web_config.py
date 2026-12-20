# SPDX-License-Identifier: GPL-3.0-or-later
from configparser import ConfigParser
from dataclasses import replace
from pathlib import Path

import pytest

from smartfire_service.daemon.config import load_settings as load_radio_settings
from smartfire_service.web.config import CameraAddress, Settings, load_settings

DEPLOY = Path(__file__).resolve().parents[3] / "deploy"


def test_default_config_denies_all_logins(tmp_path):
    assert load_settings(tmp_path / "missing.toml") == Settings()


def test_web_config_loads_valid_values(tmp_path):
    path = tmp_path / "web.toml"
    path.write_text(
        'socket = "/tmp/smartfire.sock"\nport = 9090\nallowed_logins = ["user@example.test"]\n'
        'camera_url = "http://[::1]:8081/"\n'
    )
    assert load_settings(path) == Settings(
        "/tmp/smartfire.sock", 9090, frozenset({"user@example.test"}), CameraAddress("::1", 8081)
    )


def test_web_config_loads_unix_socket(tmp_path):
    path = tmp_path / "web.toml"
    path.write_text('unix_socket = "/tmp/web.sock"\nport = 9090\n')
    assert load_settings(path) == Settings(unix_socket="/tmp/web.sock", port=9090)


@pytest.mark.parametrize(
    "source",
    [
        "unknown = 1",
        'dev_identity = "test"',
        'bind = "0.0.0.0"',
        'socket = "relative.sock"',
        f'socket = "/{"x" * 103}"',
        'unix_socket = "relative.sock"',
        'unix_socket = ""',
        'unix_socket = "/invalid\\u0000socket"',
        f'unix_socket = "/{"é" * 52}"',
        "unix_socket = 8080",
        "port = true",
        "port = 0",
        "port = 65536",
        'allowed_logins = "login"',
        "allowed_logins = [1]",
        'allowed_logins = [""]',
        'allowed_logins = ["one", "one"]',
        'allowed_logins = ["white space"]',
        'allowed_logins = ["comma,value"]',
        'allowed_logins = ["line\\nfeed"]',
        f'allowed_logins = ["{"a" * 119}"]',
        "allowed_logins = [" + ",".join(f'"user{i}"' for i in range(65)) + "]",
        'camera_url = "https://127.0.0.1"',
        'camera_url = "http://192.0.2.1"',
        'camera_url = "http://127.0.0.1.example.test"',
        'camera_url = "http://user@127.0.0.1"',
        'camera_url = "http://127.0.0.1/other"',
        'camera_url = "http://127.0.0.1?arg=1"',
        'camera_url = "http://127.0.0.1#fragment"',
        'camera_url = "http://127.0.0.1:0"',
        'camera_url = "http://127.0.0.1:65536"',
        'camera_url = "http://127.0.0.1:"',
        'camera_url = "http://[::ffff:127.0.0.1]"',
        'camera_url = "http://[::1%25lo0]"',
        'camera_url = "http://[::1]unexpected"',
    ],
)
def test_web_config_rejects_invalid_values(tmp_path, source):
    path = tmp_path / "web.toml"
    path.write_text(source)
    with pytest.raises(ValueError):
        load_settings(path)


def test_deployment_configs_match_runtime_defaults():
    assert load_settings(DEPLOY / "web.toml.example") == replace(Settings(), unix_socket="/run/smartfire-web/web.sock")
    assert load_radio_settings(DEPLOY / "radiod.toml.example") == load_radio_settings(DEPLOY / "nonexistent")


@pytest.mark.parametrize(
    ("unit", "required"),
    [
        (
            "radiod",
            {
                "User": "smartfire",
                "Group": "smartfire-cmd",
                "SupplementaryGroups": "smartfire spi gpio",
                "RuntimeDirectory": "smartfire",
                "RuntimeDirectoryMode": "0750",
                "StateDirectory": "smartfire",
                "StateDirectoryMode": "0700",
                "ReadOnlyPaths": "/etc/smartfire /run/smartfire-radio",
                "DevicePolicy": "closed",
                "WatchdogSec": "45s",
                "Restart": "on-failure",
            },
        ),
        (
            "web",
            {
                "User": "smartfire-web",
                "Group": "smartfire-cmd",
                "SupplementaryGroups": "smartfire-web",
                "RuntimeDirectory": "smartfire-web",
                "RuntimeDirectoryMode": "0750",
                "UMask": "0077",
                "PrivateDevices": "yes",
                "RestrictAddressFamilies": "AF_UNIX AF_INET",
                "IPAddressDeny": "any",
                "IPAddressAllow": "localhost",
            },
        ),
        (
            "camera",
            {
                "User": "smartfire-camera",
                "Group": "smartfire-camera",
                "SupplementaryGroups": "video",
                "DevicePolicy": "closed",
                "DeviceAllow": "/dev/video0 rw",
                "IPAddressDeny": "any",
                "IPAddressAllow": "localhost",
            },
        ),
    ],
)
def test_systemd_sandbox(unit, required):
    path = DEPLOY / "systemd" / f"smartfire-{unit}.service"
    config = ConfigParser(strict=False)
    config.read(path)
    service = config["Service"]
    common = {"NoNewPrivileges": "yes", "ProtectSystem": "strict", "ProtectHome": "yes", "PrivateTmp": "yes"}
    for key, value in (common | required).items():
        assert service[key] == value
    if unit == "radiod":
        allowed = [line for line in path.read_text().splitlines() if line.startswith("DeviceAllow=")]
        assert allowed == ["DeviceAllow=/dev/spidev0.0 rw", "DeviceAllow=/dev/gpiochip0 rw"]
    if unit == "web":
        assert "--dev-identity" not in service["ExecStart"]
    if unit == "camera":
        assert "--format=MJPEG --encoder=HW" in service["ExecStart"]


def test_shared_radio_lock_uses_non_truncating_tmpfiles_rule():
    content = (DEPLOY / "tmpfiles.d" / "smartfire-radio.conf").read_text().splitlines()
    rules = [line for line in content if not line.startswith("#")]
    assert rules == ["d /run/smartfire-radio 0755 root root -", "f /run/smartfire-radio/radio.lock 0640 root spi -"]

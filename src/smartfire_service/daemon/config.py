# SPDX-License-Identifier: GPL-3.0-or-later
"""Radiod's strict, local-only TOML configuration."""

from __future__ import annotations

import ipaddress
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, TypeVar

from smartfire import LEVEL_MAX, Config, load_config

from .. import CONFIG_DIR
from ..local_socket import MAX_TCP_PORT
from ..policy import PolicyConfig
from ..protocol import DEFAULT_SOCKET

CONFIG_PATH = CONFIG_DIR / "radiod.toml"
COMMAND_GROUP = "smartfire-cmd"
PROBE_HOST_LIMIT = 5
PROBE_PORT_DIGITS = len(str(MAX_TCP_PORT))


@dataclass(frozen=True)
class Paths:
    """Locate the driver settings, profile, state directory, and command socket."""

    profile: Path = CONFIG_DIR / "profile.json"
    radio_config: Path = CONFIG_DIR / "config.toml"
    state_dir: Path = Path("/var/lib/smartfire")
    socket: Path = Path(DEFAULT_SOCKET)


@dataclass(frozen=True)
class Connectivity:
    """Configure the internet-offline fail-safe and its TCP probes."""

    enabled: bool = True
    window_s: float = 1800
    probe_interval_s: float = 60
    probe_timeout_s: float = 5
    hosts: tuple[tuple[str, int], ...] = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))


@dataclass(frozen=True)
class MaxRun:
    """Configure the optional maximum commanded run time."""

    enabled: bool = False
    max_run_s: float = 14400


@dataclass(frozen=True)
class Radio:
    """Set the readback self-test cadence."""

    self_test_interval_s: float = 600


@dataclass(frozen=True)
class Settings:
    """Group the local radio daemon's configuration sections."""

    paths: Paths = Paths()
    policy: PolicyConfig = field(default_factory=PolicyConfig)
    connectivity: Connectivity = Connectivity()
    max_run: MaxRun = MaxRun()
    radio: Radio = Radio()


T = TypeVar("T")


def _table(value: object, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError("invalid configuration table or unknown keys")
    return value


def _paths(data: object) -> Paths:
    values = _table(data, {item.name for item in fields(Paths)})
    if any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in values.values()):
        raise ValueError("paths must be nonempty strings")
    return Paths(**{name: Path(value) for name, value in values.items()})


def _host(value: object) -> tuple[str, int]:
    if not isinstance(value, str):
        raise ValueError("probe hosts must be IP literal:port strings")
    host, sep, port = value.rpartition(":")
    if (
        not sep
        or not port.isascii()
        or not port.isdecimal()
        or len(port) > PROBE_PORT_DIGITS
        or not 1 <= int(port) <= MAX_TCP_PORT
    ):
        raise ValueError("invalid probe port")
    try:
        if host.startswith("[") and host.endswith("]"):
            return str(ipaddress.IPv6Address(host[1:-1])), int(port)
        return str(ipaddress.IPv4Address(host)), int(port)
    except ValueError as exc:
        raise ValueError("probe hosts must use IPv4 or bracketed IPv6 literals") from exc


def _section(cls: type[T], data: object, bounds: dict[str, tuple[int | float, int | float]], *options: str) -> T:
    values = _table(data, set(bounds) | set(options)).copy()
    for name, (low, high) in bounds.items():
        if name not in values:
            continue
        value = values[name]
        types = (int,) if name in ("off_repeats", "off_retry_max", "turn_on_light", "turn_on_fan") else (int, float)
        if type(value) not in types or not low <= value <= high:
            raise ValueError(f"{name} must be within {low:g} to {high:g}")
    if "enabled" in values and type(values["enabled"]) is not bool:
        raise ValueError("enabled must be a boolean")
    if "hosts" in values:
        hosts = values["hosts"]
        if not isinstance(hosts, list) or not 1 <= len(hosts) <= PROBE_HOST_LIMIT:
            raise ValueError("hosts must contain one to five addresses")
        values["hosts"] = tuple(_host(host) for host in hosts)
    return cls(**values)


def load_settings(path: Path = CONFIG_PATH) -> Settings:
    """Load strict daemon settings, using defaults for a missing file."""
    try:
        with path.open("rb") as stream:
            document = tomllib.load(stream)
    except FileNotFoundError:
        return Settings()
    root = _table(document, {"paths", "policy", "failsafe", "radio"})
    failsafe = _table(root.get("failsafe", {}), {"connectivity", "max_run"})
    return Settings(
        paths=_paths(root.get("paths", {})),
        policy=_section(
            PolicyConfig,
            root.get("policy", {}),
            {
                "off_repeats": (1, 3),
                "off_repeat_spacing_s": (2, 5),
                "off_retry_max": (1, 60),
                "turn_on_light": (0, LEVEL_MAX),
                "turn_on_fan": (0, LEVEL_MAX),
            },
        ),
        connectivity=_section(
            Connectivity,
            failsafe.get("connectivity", {}),
            {"window_s": (300, 604800), "probe_interval_s": (15, 600), "probe_timeout_s": (1, 15)},
            "enabled",
            "hosts",
        ),
        max_run=_section(MaxRun, failsafe.get("max_run", {}), {"max_run_s": (900, 604800)}, "enabled"),
        radio=_section(Radio, root.get("radio", {}), {"self_test_interval_s": (60, 3600)}),
    )


def load_configuration(path: Path, *, simulate: bool = False) -> tuple[Settings, Config]:
    """Load both configs and check the turn-on levels against the effective fireplace features."""
    settings = load_settings(path)
    config = Config() if simulate else load_config(settings.paths.radio_config)
    if settings.policy.turn_on_light is not None and not config.features.light:
        raise ValueError("policy.turn_on_light requires features.light")
    if settings.policy.turn_on_fan is not None and not config.features.fan:
        raise ValueError("policy.turn_on_fan requires features.fan")
    return settings, config

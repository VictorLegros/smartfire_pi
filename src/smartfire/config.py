# SPDX-License-Identifier: GPL-3.0-or-later
"""Typed local-admin configuration, defaults, and strict TOML loading.

Protocol facts remain in proflame2.layout and chip facts in cc1101.registers.
A missing user configuration file selects today's bring-up defaults.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from sys import float_info
from typing import TypeVar

from .cc1101.registers import (
    ABSOLUTE_MAX_TX_POWER_DBM,
    MAX_RX_BANDWIDTH_HZ,
    MIN_RX_BANDWIDTH_HZ,
    PA_TABLE_315,
    RX_OVERSAMPLE_CHOICES,
    SUPPORTED_XOSC_HZ,
    XOSC_HZ,
)
from .cc1101.settings import frequency_from_word, frequency_word
from .proflame2.layout import BAND_MAX_HZ, BAND_MIN_HZ, CHIP_RATE_BPS, DEFAULT_FREQUENCY_HZ
from .proflame2.state import Features

DEFAULT_RX_BANDWIDTH_HZ = 270_000
SWEEP_RX_BANDWIDTH_HZ = 58_000
SWEEP_HALF_SPAN_HZ = 75_000
DEFAULT_TX_POWER_DBM = -10
MAX_TX_POWER_DBM = 0
MIN_SPI_HZ = 10_000
MAX_SPI_HZ = 10_000_000
FLAME_TEST_CEILING_S = 60.0
FLAME_TEST_FLOOR_S = 10.0
MIN_STALE_RECORD_S = 60.0
MAX_STALE_RECORD_S = 24 * 60 * 60
MIN_BASELINE_AGE_S = 10.0
MAX_BASELINE_AGE_S = 120.0
OFF_SEND_RESERVE_S = 2.0
OPERATOR_POLL_S = 0.1

# Retain the verified defaults as ceilings for waits and work that can delay OFF.
DEFAULT_STATE_POLL_S = 0.0005
STATE_TIMEOUT_LIMIT_S = 0.05
TX_POLL_LIMIT_S = 0.004
TX_EXTRA_TIMEOUT_LIMIT_S = 0.25
RETRY_PAUSE_LIMIT_S = 1.0
STABLE_READ_LIMIT = 16
SPI0_LINES = frozenset({7, 8, 9, 10, 11})
GDO_CANDIDATE_LINES = tuple(line for line in range(2, 28) if line not in SPI0_LINES)


@dataclass(frozen=True)
class RadioConfig:
    """Everything that determines the register profile. Only the local admin may change these (ADR 0002)."""

    frequency_hz: int = DEFAULT_FREQUENCY_HZ
    tx_power_dbm: int = DEFAULT_TX_POWER_DBM
    rx_oversample: int = 4  # RX samples per chip (1 = chip rate, as HACS does)
    rx_bandwidth_hz: int = DEFAULT_RX_BANDWIDTH_HZ
    xosc_hz: int = XOSC_HZ
    max_tx_power_dbm: int = MAX_TX_POWER_DBM

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Check the computed carrier, supported settings and power against policy."""
        for item in fields(RadioConfig):
            if type(getattr(self, item.name)) is not int:
                raise ValueError(f"{item.name} must be an int")
        self._validate_carrier()
        if not MIN_RX_BANDWIDTH_HZ <= self.rx_bandwidth_hz <= MAX_RX_BANDWIDTH_HZ:
            raise ValueError(f"rx_bandwidth_hz must be {MIN_RX_BANDWIDTH_HZ}..{MAX_RX_BANDWIDTH_HZ}")
        if self.tx_power_dbm not in PA_TABLE_315:
            raise ValueError(f"tx_power_dbm must be one of {sorted(PA_TABLE_315)}")
        if self.max_tx_power_dbm > ABSOLUTE_MAX_TX_POWER_DBM:
            raise ValueError(f"max_tx_power_dbm cannot exceed {ABSOLUTE_MAX_TX_POWER_DBM}")
        if self.tx_power_dbm > self.max_tx_power_dbm:
            raise ValueError(f"tx_power_dbm {self.tx_power_dbm} exceeds the cap {self.max_tx_power_dbm} dBm")
        if self.rx_oversample not in RX_OVERSAMPLE_CHOICES:
            raise ValueError(f"rx_oversample must be one of {RX_OVERSAMPLE_CHOICES}")

    def _validate_carrier(self) -> None:
        if self.xosc_hz not in SUPPORTED_XOSC_HZ:
            raise ValueError(f"xosc_hz must be one of {sorted(SUPPORTED_XOSC_HZ)}")
        rounding_hz = frequency_from_word(1, self.xosc_hz) / 2
        if not BAND_MIN_HZ - rounding_hz <= self.frequency_hz <= BAND_MAX_HZ + rounding_hz:
            raise ValueError(f"frequency_hz must tune inside the fireplace band {BAND_MIN_HZ}-{BAND_MAX_HZ} Hz")
        carrier = frequency_from_word(frequency_word(self.frequency_hz, self.xosc_hz), self.xosc_hz)
        if not BAND_MIN_HZ <= carrier <= BAND_MAX_HZ:
            raise ValueError(f"frequency_hz results in carrier {carrier:.0f} Hz outside {BAND_MIN_HZ}-{BAND_MAX_HZ} Hz")

    @property
    def rx_rate_bps(self) -> int:
        """Return the raw receive sample rate in bits per second."""
        return CHIP_RATE_BPS * self.rx_oversample


def _numeric_fields(instance: object) -> None:
    for item in fields(instance):  # type: ignore[arg-type]
        value = getattr(instance, item.name)
        if item.default is None and value is None:
            continue
        if type(value) not in (int, float) or not -float_info.max <= value <= float_info.max:
            raise ValueError(f"{item.name} must be a finite number")
        if isinstance(item.default, int) and type(value) is not int:
            raise ValueError(f"{item.name} must be an int")
        if not item.name.endswith("dbm") and value <= 0:
            raise ValueError(f"{item.name} must be positive")


@dataclass(frozen=True)
class Wiring:
    """Pi SPI and GPIO wiring; these are local administration settings."""

    bus: int = 0
    cs: int = 0
    spi_hz: int = 100_000
    fast_hz: int = 4_000_000
    gpiochip: str = "/dev/gpiochip0"
    gdo0_line: int = 24
    gdo2_line: int = 25

    def __post_init__(self) -> None:
        if type(self.bus) is not int or self.bus < 0 or type(self.cs) is not int or self.cs not in (0, 1):
            raise ValueError("bus must be nonnegative and cs must be 0 or 1")
        for name, lower in (("spi_hz", MIN_SPI_HZ), ("fast_hz", 0)):
            value = getattr(self, name)
            if type(value) is not int or not lower <= value <= MAX_SPI_HZ:
                raise ValueError(f"{name} must be {lower}..{MAX_SPI_HZ}")
        for line in (self.gdo0_line, self.gdo2_line):
            if type(line) is not int or line not in GDO_CANDIDATE_LINES:
                raise ValueError("GDO line must be an available header GPIO")
        if self.gdo0_line == self.gdo2_line:
            raise ValueError("--gdo0 and --gdo2 must be different lines")
        if not isinstance(self.gpiochip, str) or not self.gpiochip:
            raise ValueError("gpiochip must be a nonempty device path")


@dataclass(frozen=True)
class Timing:
    """Host polling, timeouts, capture windows and diagnostic dwell durations, in seconds."""

    state_poll_s: float = DEFAULT_STATE_POLL_S
    state_timeout_s: float = STATE_TIMEOUT_LIMIT_S
    reset_settle_s: float = 0.001
    tx_poll_s: float = TX_POLL_LIMIT_S
    tx_extra_timeout_s: float = TX_EXTRA_TIMEOUT_LIMIT_S
    rx_poll_s: float = 0.008
    rssi_every_s: float = 0.02
    rssi_event_gap_s: float = 0.1
    noise_floor_s: float = 2.0
    listen_s: float = 20.0
    learn_s: float = 120.0
    sweep_dwell_s: float = 8.0  # Maximum wait for an RSSI event at each sweep frequency.
    retry_pause_s: float = RETRY_PAUSE_LIMIT_S
    power_check_timeout_s: float = 5.0
    monitor_minutes: float = 60.0
    monitor_window_s: float = 2.0
    monitor_keep_s: float = 1.0
    monitor_rssi_every_s: float = 0.02
    stable_read_attempts: int = STABLE_READ_LIMIT

    def __post_init__(self) -> None:
        _numeric_fields(self)
        for name, ceiling in (
            ("state_poll_s", STATE_TIMEOUT_LIMIT_S),
            ("state_timeout_s", STATE_TIMEOUT_LIMIT_S),
            ("tx_poll_s", TX_POLL_LIMIT_S),
            ("tx_extra_timeout_s", TX_EXTRA_TIMEOUT_LIMIT_S),
            ("retry_pause_s", RETRY_PAUSE_LIMIT_S),
            ("reset_settle_s", float_info.max),
            ("rx_poll_s", float_info.max),
            ("rssi_every_s", float_info.max),
            ("stable_read_attempts", STABLE_READ_LIMIT),
        ):
            floor = getattr(Timing, name) / 10
            if not floor <= getattr(self, name) <= ceiling:
                raise ValueError(f"{name} must be {floor:g}..{ceiling:g}")
        if self.monitor_keep_s > self.monitor_window_s:
            raise ValueError("monitor_keep_s cannot exceed monitor_window_s")

    @property
    def monitor_dedup_s(self) -> float:
        """Cover the monitor window, retained overlap, and half a second of scheduling margin."""
        return self.monitor_window_s + self.monitor_keep_s + 0.5


@dataclass(frozen=True)
class Thresholds:
    """Acceptance thresholds and frequency sweep settings for diagnostics."""

    learn_min_frames: int = 3
    learn_min_distinct_cmd1: int = 2
    learn_min_distinct_cmd2: int = 2
    listen_min_bursts: int = 3
    identity_reads: int = 1000
    gdo_clock_samples: int = 4000
    gdo_clock_min_transitions: int = 10
    gdo_follow_cycles: int = 5
    gdo_scan_cycles: int = 3
    pll_lock_reads: int = 20
    rise_pass_db: float = 15.0
    rise_weak_db: float = 6.0
    no_signal_dbm: float = -85.0
    noise_floor_dbm: float = -100.0
    missing_peak_dbm: float = -120.0
    tx_duration_tolerance: float = 0.15
    sweep_start_hz: int | None = None
    sweep_stop_hz: int | None = None
    sweep_step_hz: int = 25_000
    sweep_bandwidth_hz: int = SWEEP_RX_BANDWIDTH_HZ

    def __post_init__(self) -> None:
        _numeric_fields(self)
        for name in ("learn_min_frames", "learn_min_distinct_cmd1", "learn_min_distinct_cmd2"):
            minimum = getattr(Thresholds, name)
            if getattr(self, name) < minimum:
                raise ValueError(f"{name} must be at least {minimum}")
        for name in ("sweep_start_hz", "sweep_stop_hz"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or not BAND_MIN_HZ <= value <= BAND_MAX_HZ):
                raise ValueError(f"{name} must be an integer inside the fireplace band")
        if (
            self.sweep_start_hz is not None
            and self.sweep_stop_hz is not None
            and self.sweep_start_hz > self.sweep_stop_hz
        ):
            raise ValueError("sweep start must be at or below its stop")
        if not MIN_RX_BANDWIDTH_HZ <= self.sweep_bandwidth_hz <= MAX_RX_BANDWIDTH_HZ:
            raise ValueError("sweep bandwidth is outside the chip's supported range")
        if self.rise_weak_db > self.rise_pass_db:
            raise ValueError("weak signal threshold cannot exceed the pass threshold")
        if self.gdo_clock_min_transitions >= self.gdo_clock_samples:
            raise ValueError("GDO transition threshold must be below the sample count")

    def sweep_frequencies(self, center_hz: int) -> list[int]:
        """Return in-band sweep steps around the carrier, honoring explicit endpoints."""
        start = self.sweep_start_hz if self.sweep_start_hz is not None else center_hz - SWEEP_HALF_SPAN_HZ
        stop = self.sweep_stop_hz if self.sweep_stop_hz is not None else center_hz + SWEEP_HALF_SPAN_HZ
        return [hz for hz in range(start, stop + 1, self.sweep_step_hz) if BAND_MIN_HZ <= hz <= BAND_MAX_HZ]


@dataclass(frozen=True)
class SafetyLimits:
    """Local limits for flame-test duration and the age of saved and observed states."""

    flame_on_max_s: float = FLAME_TEST_CEILING_S
    stale_record_s: float = 3600.0
    baseline_max_age_s: float = 60.0

    def __post_init__(self) -> None:
        _numeric_fields(self)
        if not FLAME_TEST_FLOOR_S <= self.flame_on_max_s <= FLAME_TEST_CEILING_S:
            raise ValueError(f"flame_on_max_s must be {FLAME_TEST_FLOOR_S:g}..{FLAME_TEST_CEILING_S:g} seconds")
        if not MIN_STALE_RECORD_S <= self.stale_record_s <= MAX_STALE_RECORD_S:
            raise ValueError(f"stale_record_s must be {MIN_STALE_RECORD_S}..{MAX_STALE_RECORD_S} seconds")
        if not MIN_BASELINE_AGE_S <= self.baseline_max_age_s <= MAX_BASELINE_AGE_S:
            raise ValueError(f"baseline_max_age_s must be {MIN_BASELINE_AGE_S:g}..{MAX_BASELINE_AGE_S:g} seconds")

    def flame_duration(self, seconds: float | None = None) -> float:
        """Resolve a shorter flame-test override within the configured and fixed limits."""
        if seconds is None:
            return self.flame_on_max_s
        limit = self.flame_on_max_s
        if type(seconds) not in (int, float) or not FLAME_TEST_FLOOR_S <= seconds <= limit:
            raise ValueError(f"flame duration must be at least {FLAME_TEST_FLOOR_S:g} and at most {limit:g} seconds")
        return seconds


@dataclass(frozen=True)
class Config:
    """One complete configuration passed through the bring-up session."""

    radio: RadioConfig = field(default_factory=RadioConfig)
    wiring: Wiring = field(default_factory=Wiring)
    timing: Timing = field(default_factory=Timing)
    thresholds: Thresholds = field(default_factory=Thresholds)
    safety: SafetyLimits = field(default_factory=SafetyLimits)
    features: Features = field(default_factory=Features)


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "smartfire" / "config.toml"


_Section = TypeVar("_Section", RadioConfig, Wiring, Timing, Thresholds, SafetyLimits, Features)


def _section(kind: type[_Section], values: object) -> _Section:
    if not isinstance(values, dict):
        raise ValueError(f"{kind.__name__} must be a TOML table")
    allowed = {item.name for item in fields(kind)}
    if kind is RadioConfig:
        allowed.remove("max_tx_power_dbm")  # An explicit CLI flag is required in each invocation.
    unknown = set(values) - allowed
    if unknown:
        raise ValueError(f"unknown {kind.__name__} keys: {sorted(unknown)}")
    return kind(**values)


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> Config:
    """Load strict TOML sections; a missing file selects defaults and all other errors propagate."""
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        return Config()
    unknown = set(data) - {item.name for item in fields(Config)}
    if unknown:
        raise ValueError(f"unknown configuration sections: {sorted(unknown)}")
    return Config(
        radio=_section(RadioConfig, data.get("radio", {})),
        wiring=_section(Wiring, data.get("wiring", {})),
        timing=_section(Timing, data.get("timing", {})),
        thresholds=_section(Thresholds, data.get("thresholds", {})),
        safety=_section(SafetyLimits, data.get("safety", {})),
        features=_section(Features, data.get("features", {})),
    )

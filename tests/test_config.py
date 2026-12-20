# SPDX-License-Identifier: GPL-3.0-or-later
"""Strict configuration parsing, injected defaults and CLI precedence."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from smartfire.bringup import cli
from smartfire.bringup.rig import SimRig
from smartfire.cc1101.registers import Reg
from smartfire.config import Config, RadioConfig, SafetyLimits, Thresholds, Timing, Wiring, load_config


def test_missing_configuration_uses_defaults(tmp_path):
    assert load_config(tmp_path / "missing.toml") == Config()


def test_toml_overrides_all_sections(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        "[radio]\nfrequency_hz = 315060000\nrx_oversample = 8\n"
        "[wiring]\ncs = 1\nspi_hz = 50000\n"
        "[timing]\nrx_poll_s = 0.003\nlisten_s = 5.0\n"
        "[thresholds]\nidentity_reads = 25\nrise_pass_db = 12.0\nlisten_min_bursts = 4\n"
        "[safety]\nstale_record_s = 120\nflame_on_max_s = 15.0\nbaseline_max_age_s = 45\n"
        "[features]\nlight = false\nfront = true\n"
    )
    config = load_config(path)
    assert config.radio.frequency_hz == 315_060_000
    assert config.radio.rx_oversample == 8
    assert config.wiring.cs == 1 and config.wiring.spi_hz == 50_000
    assert config.timing.rx_poll_s == 0.003 and config.timing.listen_s == 5
    assert config.thresholds.identity_reads == 25 and config.thresholds.rise_pass_db == 12
    assert config.thresholds.listen_min_bursts == 4
    assert config.safety.stale_record_s == 120 and config.safety.flame_on_max_s == 15
    assert config.safety.baseline_max_age_s == 45
    assert not config.features.light and config.features.front


@pytest.mark.parametrize(
    "text",
    [
        "[unknown]\nvalue=1",
        "[timing]\ntypo=1",
        "timing=2",
        '[radio]\nfrequency_hz="315060000"',
        "[radio]\nrx_oversample=true",
        "[timing]\nstate_poll_s=nan",
        "[timing]\nrx_poll_s=0",
        "[thresholds]\nidentity_reads=1.5",
        "[thresholds]\nsweep_step_hz=0",
        "[safety]\nflame_on_max_s=61",
        "[safety]\noff_attempts=true",
        "[safety]\noff_attempts=50",
        "[safety]\noff_confirm_timeout_s=3600",
        "[safety]\noff_attempts=3",
        "[safety]\noff_confirm_timeout_s=30",
        "[radio]\nmax_tx_power_dbm=10",
        "[timing]\ntx_poll_s=3600",
        "[timing]\nstate_poll_s=3600",
        "[timing]\nstate_timeout_s=3600",
        "[timing]\ntx_extra_timeout_s=3600",
        "[timing]\nretry_pause_s=3600",
        "[timing]\nstable_read_attempts=1000000",
        "[wiring]\ngdo0_line=9",
    ],
)
def test_invalid_toml_is_rejected(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises((ValueError, TypeError)):
        load_config(path)


@pytest.mark.parametrize(
    ("kind", "values"),
    [
        (RadioConfig, {"frequency_hz": 433_000_000}),
        (RadioConfig, {"tx_power_dbm": 10}),
        (Wiring, {"gdo0_line": 25}),
        (Wiring, {"spi_hz": 1}),
        (Wiring, {"bus": True}),
        (Timing, {"state_timeout_s": float("inf")}),
        (Timing, {"monitor_keep_s": 3}),
        (Thresholds, {"sweep_start_hz": 316_000_000}),
        (Thresholds, {"rise_weak_db": 20}),
    ],
)
def test_typed_configuration_checks_bounds(kind, values):
    with pytest.raises(ValueError):
        kind(**values)


@pytest.mark.parametrize("seconds", [False, 0, 9.99, float("inf"), float("nan"), 16, 61])
def test_flame_override_respects_configured_limits(seconds):
    with pytest.raises(ValueError, match="at most 15"):
        SafetyLimits(flame_on_max_s=15).flame_duration(seconds)


def test_cli_overrides_file_and_preserves_other_values(monkeypatch):
    config = Config(
        radio=RadioConfig(frequency_hz=315_060_000, rx_oversample=8),
        wiring=Wiring(cs=1),
        timing=Timing(state_poll_s=0.002),
    )
    monkeypatch.setattr(cli, "load_config", lambda: config)
    simulator = Mock(side_effect=SimRig)
    monkeypatch.setattr(cli, "SimRig", simulator)
    assert cli.main(["diag", "spi", "--sim", "--cs", "0", "--oversample", "2", "--freq", "314973000"]) == cli.EXIT_PASS
    settings = simulator.call_args.args[0]
    assert settings.radio.frequency_hz == 314_973_000
    assert settings.radio.rx_oversample == 2
    assert settings.wiring.cs == 0
    assert settings.timing is config.timing


def test_driver_receives_session_timing():
    config = replace(Config(), timing=Timing(state_poll_s=0.002, state_timeout_s=0.01))
    with SimRig(config, {"no_xtal"}) as rig:
        driver = rig.radio()
        assert driver.timing is config.timing
        driver.write_reg(Reg.ADDR, 3)
        assert driver.read_reg(Reg.ADDR) == 0  # No crystal: reads are undriven.


def test_cli_frequency_precedence_preserves_learned_default(tmp_path, monkeypatch):
    from smartfire.proflame2.state import FireplaceState
    from smartfire.simulation.scenario import SIM_REMOTE
    from smartfire.store import LearnedRecord, save_record

    path = tmp_path / "profile.json"
    save_record(LearnedRecord(SIM_REMOTE, FireplaceState(), frequency_hz=314_973_000), path)
    config = Config(radio=RadioConfig(frequency_hz=315_060_000))
    monkeypatch.setattr(cli, "load_config", lambda: config)
    simulator = Mock(side_effect=SimRig)
    monkeypatch.setattr(cli, "SimRig", simulator)
    args = ["diag", "replay", "--sim", "--profile", str(path)]
    assert cli.main(args) == cli.EXIT_FAIL  # No transmit flag.
    assert simulator.call_args.args[0].radio.frequency_hz == 314_973_000
    assert cli.main([*args, "--freq", "315060000"]) == cli.EXIT_FAIL
    assert simulator.call_args.args[0].radio.frequency_hz == 315_060_000


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("safety", "flame_on_max_s", "9.99"),
        ("safety", "stale_record_s", "59"),
        ("safety", "stale_record_s", "1e12"),
        ("safety", "baseline_max_age_s", "9.99"),
        ("safety", "baseline_max_age_s", "120.01"),
        ("safety", "baseline_max_age_s", "true"),
        ("safety", "baseline_max_age_s", "nan"),
        ("features", "light", "1"),
        ("timing", "state_poll_s", "0.000049"),
        ("timing", "state_timeout_s", "1e-9"),
        ("timing", "reset_settle_s", "0.000099"),
        ("timing", "tx_poll_s", "0.000399"),
        ("timing", "tx_extra_timeout_s", "0.0249"),
        ("timing", "rx_poll_s", "0.000799"),
        ("timing", "rssi_every_s", "0.0019"),
        ("timing", "retry_pause_s", "0.099"),
        ("timing", "stable_read_attempts", "1"),
        ("thresholds", "learn_min_frames", "2"),
        ("thresholds", "learn_min_distinct_cmd1", "1"),
        ("thresholds", "learn_min_distinct_cmd2", "1"),
        ("radio", "frequency_hz", "1" + "0" * 350),
        ("timing", "state_timeout_s", "1" + "0" * 350),
        ("thresholds", "rise_pass_db", "1" + "0" * 350),
    ],
)
def test_configuration_rejections_name_the_field(tmp_path, section, field, value):
    path = tmp_path / "config.toml"
    path.write_text(f"[{section}]\n{field}={value}\n")
    with pytest.raises((ValueError, TypeError), match=field):
        load_config(path)


def test_safety_and_timing_boundaries_are_inclusive():
    assert SafetyLimits(flame_on_max_s=10, stale_record_s=60).flame_duration(10) == 10
    assert SafetyLimits(flame_on_max_s=60, stale_record_s=86400).flame_duration(60) == 60
    assert SafetyLimits().baseline_max_age_s == 60
    assert SafetyLimits(baseline_max_age_s=10).baseline_max_age_s == 10
    assert SafetyLimits(baseline_max_age_s=120).baseline_max_age_s == 120
    assert Timing(state_timeout_s=0.005, state_poll_s=0.05).state_timeout_s == 0.005


def test_cli_power_above_default_cap_requires_explicit_override(monkeypatch):
    monkeypatch.setattr(cli, "load_config", Config)
    args = ["diag", "spi", "--sim", "--power", "10"]
    assert cli.main(args) == cli.EXIT_USAGE
    assert cli.main([*args, "--max-power", "10"]) == cli.EXIT_PASS

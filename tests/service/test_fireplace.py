# SPDX-License-Identifier: GPL-3.0-or-later
"""Driver facade readback, TX validation, cleanup, and shared radio ownership."""

from dataclasses import replace

import pytest

from smartfire import CommandRejectedError, Config, Features, Fireplace, FireplaceState, RadioInUseError
from smartfire.bringup.rig import HardwareRig
from smartfire.cc1101.registers import Reg, Strobe
from smartfire.radio.lock import RadioLock
from smartfire.simulation.cc1101 import SimulatedCC1101
from smartfire.simulation.gpio import SimGpio
from smartfire_service.daemon import simulation_record
from smartfire_service.daemon.storage import AUDIT_BACKUPS, Storage


def test_readback_only_and_exactly_one_bounded_burst(monkeypatch):
    chips = []

    class Capture(SimulatedCC1101):
        def __init__(self):
            super().__init__()
            self.transfers = []
            chips.append(self)

        def xfer(self, data):
            self.transfers.append(tuple(data))
            return super().xfer(data)

    monkeypatch.setattr("smartfire.fireplace.SimulatedCC1101", Capture)
    cfg = replace(Config(), features=Features(fan=False))
    learned = simulation_record()
    with Fireplace.open(cfg, learned, simulate=True) as fireplace:
        assert fireplace.self_test().ok
        chip = chips[0]
        assert (Strobe.STX,) not in chip.transfers
        for invalid in (
            FireplaceState(power=True),
            FireplaceState(thermostat=True),
            FireplaceState(fan=1),
            object(),
        ):
            with pytest.raises(CommandRejectedError):
                fireplace.send(invalid)
        assert (Strobe.STX,) not in chip.transfers
        result = fireplace.send(FireplaceState(power=True, flame=6))
        assert result.sent
        assert 0 < result.airtime_s < 1
        assert chip.transfers.count((Strobe.STX,)) == 1
        assert fireplace.self_test().ok
        chip.xfer([Reg.FREQ1, 0])
        assert not fireplace.self_test().ok
        fireplace.close()
        assert not fireplace.self_test().ok
        assert not fireplace.send(FireplaceState(power=True, flame=6)).sent
        assert chip.transfers.count((Strobe.STX,)) == 1


def test_failed_simulated_transmission_does_not_raise_or_retry(monkeypatch):
    broken = SimulatedCC1101(faults={"no_lock"})
    monkeypatch.setattr("smartfire.fireplace.SimulatedCC1101", lambda: broken)
    with Fireplace.open(Config(), simulation_record(), simulate=True) as fireplace:
        assert not fireplace.send(FireplaceState(power=True, flame=6)).sent


def test_facade_and_diagnostics_share_same_hardware_lock(tmp_path, monkeypatch):
    lock_path = tmp_path / "config" / "radio.lock"
    chip = SimulatedCC1101()
    monkeypatch.setattr("smartfire.fireplace.RadioLock", lambda **kwargs: RadioLock(lock_path))
    monkeypatch.setattr("smartfire.fireplace.SpidevTransport", lambda *args: chip)
    monkeypatch.setattr("smartfire.fireplace.GpiodInputs", lambda *args: SimGpio(chip, {24: 0, 25: 2}))
    diagnostics = HardwareRig(Config(), lock_path=lock_path)

    with Fireplace.open(Config(), simulation_record()), pytest.raises(RadioInUseError), diagnostics:
        pytest.fail("diagnostics acquired the radio during the facade session")
    with diagnostics, pytest.raises(RadioInUseError), Fireplace.open(Config(), simulation_record()):
        pytest.fail("facade acquired the radio during diagnostics")


def test_audit_rotation_caps_retained_files(tmp_path, monkeypatch):
    monkeypatch.setattr("smartfire_service.daemon.storage.AUDIT_LIMIT", 64)
    storage = Storage(tmp_path)
    for index in range(10):
        storage.audit({"index": index, "padding": "f" * 35})
    active = storage.audit_path
    assert sorted(file.name for file in tmp_path.iterdir()) == [
        active.name,
        *(f"{active.name}.{index}" for index in range(1, AUDIT_BACKUPS + 1)),
    ]
    assert '"index":9' in active.read_text()
    assert '"index":6' in active.with_name(f"{active.name}.3").read_text()


def test_hardware_facade_needs_trusted_shared_lock_before_opening_buses(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from smartfire import FireplaceError
    from smartfire.radio import lock

    private = tmp_path / "standalone" / "radio.lock"
    shared = tmp_path / "system" / "radio.lock"
    bus = Mock()
    monkeypatch.setattr(lock, "USE_SHARED_LOCK", True)
    monkeypatch.setattr(lock, "DEFAULT_RADIO_LOCK_PATH", private)
    monkeypatch.setattr(lock, "SYSTEM_RADIO_LOCK_PATH", shared)
    monkeypatch.setattr("smartfire.fireplace.SpidevTransport", bus)
    with pytest.raises(FireplaceError), Fireplace.open(Config(), simulation_record()):
        pytest.fail("facade opened without a provisioned lock")
    bus.assert_not_called()
    with HardwareRig(Config()):
        assert private.is_file()

    shared.parent.mkdir(mode=0o777)
    shared.parent.chmod(0o777)
    shared.touch()
    with pytest.raises(FireplaceError), Fireplace.open(Config(), simulation_record()):
        pytest.fail("facade accepted a writable lock directory")
    with pytest.raises(PermissionError), HardwareRig(Config()):
        pytest.fail("diagnostics ignored an unsafe system lock directory")
    bus.assert_not_called()

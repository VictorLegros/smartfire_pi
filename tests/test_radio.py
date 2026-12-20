# SPDX-License-Identifier: GPL-3.0-or-later
"""CC1101 driver and profile tests against the simulator."""

import math
from types import SimpleNamespace

import pytest

from smartfire.cc1101.driver import CC1101, CalibrationError, TxUnderflowError, rssi_to_dbm
from smartfire.cc1101.registers import FREQ_WORD_LIMIT, FSCAL1_LOCK_FAILED, READ, MarcState, Reg, Status, Strobe
from smartfire.cc1101.settings import (
    channel_bandwidth_registers,
    data_rate_registers,
    frequency_from_word,
    frequency_word,
)
from smartfire.config import Config, RadioConfig, Timing
from smartfire.proflame2.codec import Frame, burst_chips, chips_to_bytes
from smartfire.proflame2.layout import CHIP_RATE_BPS, CHIPS_PER_FRAME
from smartfire.proflame2.state import FireplaceState
from smartfire.radio.proflame_radio import (
    ProflameRadio,
    RxReport,
    decode_sample_bursts,
    measure_burst_timing,
    rssi_transmission_count,
    rssi_transmissions,
    tx_burst_timing,
)
from smartfire.radio.tuning import rx_profile, tx_profile
from smartfire.simulation.cc1101 import SimulatedCC1101
from smartfire.simulation.scenario import SIM_REMOTE

BURST = bytes(range(122))  # a full 5-copy burst is 122 bytes (~407 ms at 2400 bps)


def make(faults=(), **kw):
    sim = SimulatedCC1101(faults=set(faults), **kw)
    return sim, CC1101(sim, timing=Timing(), clock=sim.clock, sleep=sim.clock.sleep)


def tx_ready(faults=()):
    sim, radio = make(faults)
    radio.reset()
    assert radio.configure(*tx_profile(RadioConfig())) == []
    return sim, radio


def test_frequency_and_rate_arithmetic():
    word = frequency_word(314_973_000)
    assert abs(frequency_from_word(word) - 314_973_000) < 200  # resolution ~397 Hz
    with pytest.raises(ValueError):
        frequency_word(FREQ_WORD_LIMIT * 26e6 / 65536)  # FREQ2 bits 7:6 must stay zero
    e, _m, actual = data_rate_registers(2400)
    assert abs(actual - 2400) < 2 and 0 <= e <= 15
    assert channel_bandwidth_registers(270_000)[2] >= 270_000
    with pytest.raises(ValueError):
        channel_bandwidth_registers(900_000)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"frequency_hz": 433_920_000},
        {"xosc_hz": 18_900_000},  # would put the real carrier near 433 MHz on a 26 MHz chip
        {"rx_bandwidth_hz": 10_000},
        {"rx_bandwidth_hz": 900_000},
        {"tx_power_dbm": 10},  # above the default 0 dBm cap
        {"tx_power_dbm": 3},  # not a PATABLE step
        {"max_tx_power_dbm": 20},
        {"rx_oversample": 3},
    ],
)
def test_settings_refuse_unsafe_or_invalid_values(kwargs):
    with pytest.raises(ValueError):
        RadioConfig(**kwargs)


def test_power_above_default_cap_needs_explicit_cap():
    assert RadioConfig(tx_power_dbm=10, max_tx_power_dbm=10).tx_power_dbm == 10


@pytest.mark.parametrize("build", [tx_profile, rx_profile])
def test_application_profile_builders_reject_unvalidated_settings(build):
    with pytest.raises(ValueError, match="validated RadioConfig"):
        build(SimpleNamespace(frequency_hz=433_000_000, tx_power_dbm=10))


def test_reset_identity_configure_calibrate():
    sim, radio = make()
    assert radio.reset().ready
    assert radio.identity() == (0x00, 0x14)
    assert radio.configure(*tx_profile(RadioConfig())) == []
    assert sim.regs[Reg.MDMCFG2] == 0x30 and sim.patable[1] == 0x34
    assert radio.calibrate().ok
    transactions = [entry.tx for entry in radio.trace]
    sentinel_write = transactions.index((Reg.FSCAL1, FSCAL1_LOCK_FAILED))
    assert transactions[sentinel_write + 1 : sentinel_write + 3] == [(Reg.FSCAL1 | READ, 0), (Strobe.SCAL,)]


@pytest.mark.parametrize("bad", [Status.MARCSTATE, 0x35, 0x30, 0x3E, 0x3F])
def test_register_access_rejects_strobe_and_special_addresses(bad):
    sim, radio = make()
    before = len(radio.trace)
    with pytest.raises(ValueError):
        radio.read_reg(bad)
    with pytest.raises(ValueError):
        radio.write_reg(bad, 0)
    assert len(radio.trace) == before  # nothing reached the chip (0x35 would have been STX)
    assert sim.marc == MarcState.IDLE


def test_burst_access_limited_to_config_patable_fifo():
    _, radio = make()
    with pytest.raises(ValueError):
        radio.read_burst(0x35, 1)


def test_transmit_refuses_when_calibration_fails():
    sim, radio = tx_ready({"no_lock"})
    assert not radio.calibrate().ok
    with pytest.raises(CalibrationError):
        radio.transmit(BURST, 2400)
    assert sim.transmitted == bytearray()  # never keyed
    assert radio.marcstate() == MarcState.IDLE


def test_transmit_refuses_before_calibration_when_sentinel_write_is_lost():
    sim, radio = tx_ready({"drop_calibration_sentinel"})
    stale = radio.read_reg(Reg.FSCAL1)
    assert stale != FSCAL1_LOCK_FAILED
    radio.trace.clear()
    with pytest.raises(CalibrationError, match="sentinel readback differs"):
        radio.transmit(BURST, 2400)
    assert (Reg.FSCAL1 | READ, 0) in [entry.tx for entry in radio.trace]
    assert all(entry.tx not in {(Strobe.SCAL,), (Strobe.STX,)} for entry in radio.trace)
    assert sim.transmitted == bytearray() and radio.marcstate() == MarcState.IDLE


@pytest.mark.parametrize("rate", [0, -2400, math.nan, math.inf])
def test_transmit_validates_rate_before_keying(rate):
    sim, radio = tx_ready()
    with pytest.raises(ValueError):
        radio.transmit(BURST, rate)
    assert sim.transmitted == bytearray() and radio.marcstate() == MarcState.IDLE


def test_transmit_full_burst_with_refill():
    sim, radio = tx_ready()
    report = radio.transmit(BURST, 2400)
    assert bytes(sim.transmitted) == BURST
    assert report.reached_tx and report.stopped_cleanly and not report.underflow
    assert report.states[-1] == "IDLE"
    assert abs(report.duration_s - report.expected_duration_s) < 0.02
    assert report.min_fifo_level > 0


def test_transmit_is_exact_despite_status_register_glitches():
    sim, radio = tx_ready({"status_glitch"})
    radio.transmit(BURST, 2400)
    assert bytes(sim.transmitted) == BURST  # errata workaround: re-read until two reads agree


def test_transmit_underflow_is_detected_and_recovered():
    _, radio = tx_ready()
    with pytest.raises(TxUnderflowError):
        radio.transmit(BURST, 2400, poll_s=0.5)  # refill far too slow: 64 bytes last ~213 ms
    assert radio.marcstate() == MarcState.IDLE


def test_idle_recovers_from_fifo_error_states():
    sim, radio = tx_ready()
    sim.marc = MarcState.TXFIFO_UNDERFLOW  # SIDLE alone doesn't exit this state on silicon
    radio.idle()
    assert radio.marcstate() == MarcState.IDLE


def rx_ready(faults=(), **kw):
    sim, radio = make(faults, **kw)
    radio.reset()
    radio.configure(*rx_profile(RadioConfig()))
    return sim, radio


def test_receive_streams_scheduled_bytes_and_rssi():
    sim, radio = rx_ready(rssi_fn=lambda t, f: -45.0)
    sim.schedule_rx(bytes([0xAA, 0x55]) * 100)
    report = radio.receive(0.3)
    assert report.overflows == 0 and report.stopped_cleanly
    assert bytes(report.data[:200]) == bytes([0xAA, 0x55]) * 100
    assert report.rssi and all(abs(dbm + 45.0) <= 0.5 for _, dbm in report.rssi)


def test_receive_never_reads_the_last_fifo_byte_during_reception():
    sim, radio = rx_ready({"rx_last_byte_dup"})
    pattern = bytes(range(1, 256)) * 4
    sim.schedule_rx(pattern)
    report = radio.receive(1.0)
    assert sim.last_byte_reads_in_rx == 0
    assert bytes(report.data[: len(pattern)]) == pattern  # no corruption from the errata


def test_overflow_drains_records_gap_and_splits_segments():
    sim, radio = rx_ready()
    sim.schedule_rx(bytes([0x11]) * 2000)
    report = radio.receive(0.5, poll_s=0.2)  # 9600 bps fills 64 bytes in ~53 ms: polling too slow
    assert report.overflows >= 1 and report.gap_offsets
    segments = report.segments()
    assert len(segments) == len(report.gap_offsets) + (1 if report.gap_offsets[-1] < len(report.data) else 0)
    assert segments[0][:64] == bytes([0x11]) * 64  # drained bytes before the gap are kept


def test_rssi_conversion():
    assert rssi_to_dbm(0) == -74.0
    assert rssi_to_dbm(0x80) == -138.0
    assert rssi_to_dbm(60) == -44.0


def test_rssi_counts_events_independently_of_decoded_data():
    report = RxReport()
    report.rssi = [(i * 0.02, -100.0) for i in range(50)]
    for index in (2, 5, 10, 20, 25, 40):
        report.rssi[index] = (index * 0.02, -80.0)
    assert rssi_transmissions(report, 15.0, 0.101) == [(0.04, 0.2), (0.4, 0.5), (0.8, 0.8)]
    assert rssi_transmission_count(report, 15.0, 0.101) == 3
    assert rssi_transmission_count(RxReport(), 15.0, 0.1) == 0


def test_sample_timing_at_one_sample_per_chip_preserves_overflow_boundaries():
    gap = 18  # The 200-chip stride ends on a FIFO byte boundary.
    frame = Frame.encode(FireplaceState(), SIM_REMOTE)
    data = chips_to_bytes(burst_chips(frame, copies=2, gap_chips=gap))
    report = RxReport(data=bytearray(data * 2), overflows=1, gap_offsets=[len(data)])
    bursts, _ = decode_sample_bursts(report, oversample=1)
    assert [[f.start_sample for f in burst] for burst in bursts] == [[0, 200], [400, 600]]
    timing = measure_burst_timing(bursts, 1, report, [])
    assert timing.spacing_chips == CHIPS_PER_FRAME + gap and timing.gap_chips == gap


@pytest.mark.parametrize(("rssi_start", "rssi_copies", "inferred"), [(270, 5, 6), (1670, None, 5)])
def test_rssi_alignment_stops_at_the_first_overflow(rssi_start, rssi_copies, inferred):
    frame = Frame.encode(FireplaceState(), SIM_REMOTE)
    delay = bytes(50)
    data = delay + chips_to_bytes(burst_chips(frame, copies=5, gap_chips=18))
    start = rssi_start / CHIP_RATE_BPS
    end = (rssi_start + 1040) / CHIP_RATE_BPS
    report = RxReport(
        data=bytearray(data * 2),
        overflows=1,
        gap_offsets=[len(data)],
        rssi=[(0, -100), (start, -45), (end, -45), (2, -100)],
    )
    bursts, _ = decode_sample_bursts(report, oversample=1)
    assert [burst[0].start_sample for burst in bursts] == [400, 1800]
    timing = measure_burst_timing(bursts, 1, report, [(start, end)])
    assert timing.observed_copies == [5, 5]
    assert timing.rssi_copies == rssi_copies and timing.inferred_copies == inferred


@pytest.mark.parametrize(
    ("copies", "gap", "effective", "note"),
    [
        (3, 8, (5, 8), ""),
        (9, 40, (9, 40), ""),
        (10, 22, (10, 22), ""),
        (10, 23, (5, 12), "exceeds 255 bytes"),
        (11, 8, (5, 12), "out of range"),
        (5, 41, (5, 12), "out of range"),
    ],
)
def test_tx_burst_timing_bounds(copies, gap, effective, note):
    timing = tx_burst_timing(copies, gap)
    assert (timing.copies, timing.gap_chips) == effective
    assert (note in timing.note) if note else not timing.note


@pytest.mark.parametrize(
    ("active", "wait", "duration"),
    [
        ((0.2, 0.5), 2.0, (0.55, 0.63)),
        ((0.8, 1.25), 1.0, (1.30, 1.38)),
        ((4.0, 5.0), 1.0, (1.0, 1.05)),
        ((0.2, 5.0), 4.0, (1.13, 1.25)),
    ],
)
def test_event_driven_receive_waits_for_signal_and_stops_after_a_bounded_burst(active, wait, duration):
    _, chip = make(rssi_fn=lambda timestamp, frequency: -45.0 if active[0] <= timestamp < active[1] else -100.0)
    config = Config()
    radio = ProflameRadio(lambda: chip, config)
    radio.start_session()
    report = radio.listen_for_transmission(wait, settings=config.radio, floor_dbm=-100.0)
    assert duration[0] <= report.duration_s <= duration[1]
    assert report.stopped_cleanly and chip.marcstate() == MarcState.IDLE
    assert bool(any(dbm > -100.0 for _, dbm in report.rssi)) is (active[0] < wait)
    if active[1] < wait + 0.5 and active[0] < wait:
        last_hot = max(t for t, dbm in report.rssi if dbm > -100)
        assert report.duration_s - last_hot >= config.timing.rssi_event_gap_s


def test_rx_entry_failure_still_cleans_up(monkeypatch):
    from smartfire.cc1101.driver import StateTimeoutError, TransferPhase

    sim, radio = rx_ready()
    real_wait = radio.wait_marcstate

    def wait(accept, timeout_s, poll_s=None):
        if MarcState.RX in accept:
            raise StateTimeoutError("simulated RX entry failure")
        return real_wait(accept, timeout_s, poll_s)

    monkeypatch.setattr(radio, "wait_marcstate", wait)
    with pytest.raises(StateTimeoutError, match="RX entry"):
        radio.receive(0.1)
    assert sim.marc == MarcState.IDLE
    sim.clock.sleep(0.01)  # A queued transition would put the chip back into RX.
    assert radio.marcstate() == MarcState.IDLE
    assert radio.phase is TransferPhase.STOP


def test_tx_cleanup_still_runs_when_final_state_read_fails(monkeypatch):
    from smartfire.cc1101.driver import TransferPhase

    sim, radio = tx_ready()
    real_state = radio.marcstate
    failed = []

    def state():
        if radio.phase is TransferPhase.STOP and not failed:
            failed.append(True)
            raise OSError("simulated cleanup state read failure")
        return real_state()

    monkeypatch.setattr(radio, "marcstate", state)
    with pytest.raises(OSError, match="cleanup state read"):
        radio.transmit(bytes(122), CHIP_RATE_BPS)
    assert sim.marc == MarcState.IDLE and not sim.tx_fifo
    assert failed == [True]

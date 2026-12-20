# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 1 · spi: self-contained operator diagnostic stage."""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from enum import Enum

from ...cc1101.driver import CC1101
from ...cc1101.registers import (
    EXPECTED_PARTNUM,
    KNOWN_VERSIONS,
    READBACK_PATTERNS,
    STATUS_READY_IDLE,
    UNDRIVEN_STATUS_VALUES,
    Reg,
    Strobe,
)
from ..constants import CE_PIN
from ..report import Level, StageResult
from ..rig import Rig
from ..shared import radio_errors


class Probe(Enum):
    """SPI probe classification used by the diagnostic decision table."""

    PASS = "pass"
    UNDRIVEN = "undriven"  # A constant all-low/all-high MISO means the chip is not answering.
    FAIL = "fail"


def _gdo0_clock_alive(rig: Rig) -> bool | None:
    """After reset GDO0 outputs CLK_XOSC/192. Toggling proves power + crystal + the GDO0 wire."""
    gpio = rig.open_gpio([rig.cfg.wiring.gdo0_line])
    if gpio is None:
        return None
    reads = [gpio.read(rig.cfg.wiring.gdo0_line) for _ in range(rig.cfg.thresholds.gdo_clock_samples)]
    return (
        sum(previous != following for previous, following in itertools.pairwise(reads))
        >= rig.cfg.thresholds.gdo_clock_min_transitions
    )


class Observation(Enum):
    """Observed failure classes independent of their user-facing diagnoses."""

    NOT_READY = "not_ready"
    UNEXPECTED_STATUS = "unexpected_status"
    UNSTABLE_IDENTITY = "unstable_identity"
    MOSI_LOW = "mosi_low"
    WRONG_PART = "wrong_part"


@dataclass(frozen=True)
class Diagnosis:
    """A stable report template for one observed SPI failure."""

    check: str
    message: str
    cause: str
    next_step: str


DIAGNOSES = {
    Observation.NOT_READY: Diagnosis(
        "status",
        "{tag}: CHIP_RDYn never cleared, status {status}",
        "crystal not running or brownout",
        "check supply (3.3 V, GND), `vcgencmd get_throttled`; swap the module",
    ),
    Observation.UNEXPECTED_STATUS: Diagnosis(
        "status",
        "{tag}: unexpected status after reset {status} (expected 0x{expected:02X}: ready, IDLE)",
        "bit errors on MISO or a wrong SPI mode",
        "reseat SO/SCK; rerun with --hz 50000",
    ),
    Observation.UNSTABLE_IDENTITY: Diagnosis(
        "identity",
        "{tag}: identity unstable over {reads} reads: {top}",
        "signal integrity: loose or long jumpers, or SPI clock too high",
        "reseat/shorten leads; lower --hz",
    ),
    Observation.MOSI_LOW: Diagnosis(
        "identity",
        "{tag}: every byte read back is the chip status byte 0x{expected:02X}",
        "SI (MOSI) open or stuck low: the chip sees each access as a write and answers with its status",
        "continuity SI -> GPIO10 (pin 19)",
    ),
    Observation.WRONG_PART: Diagnosis(
        "identity",
        "{tag}: PARTNUM 0x{part:02X} VERSION 0x{version:02X}, not a CC1101 identity",
        "not a CC1101, or bit-shifted reads (SCK problem / SPI mode)",
        "check SCK -> GPIO11 (pin 23)",
    ),
}


def _diagnose(result: StageResult, observation: Observation, **values: object) -> Probe:
    diagnosis = DIAGNOSES[observation]
    result.add(
        diagnosis.check,
        Level.FAIL,
        diagnosis.message.format(expected=STATUS_READY_IDLE, **values),
        cause=diagnosis.cause,
        next_step=diagnosis.next_step,
    )
    return Probe.FAIL


def _probe_status(radio: CC1101, rig: Rig, result: StageResult, tag: str) -> Probe:
    radio.strobe(Strobe.SRES)
    rig.sleep(rig.cfg.timing.reset_settle_s)
    status = radio.status()
    deadline = rig.clock() + rig.cfg.timing.state_timeout_s
    while not status.ready and status.raw not in UNDRIVEN_STATUS_VALUES and rig.clock() < deadline:
        rig.sleep(rig.cfg.timing.state_poll_s)
        status = radio.status()
    if status.raw in UNDRIVEN_STATUS_VALUES:
        return Probe.UNDRIVEN
    if not status.ready:
        return _diagnose(result, Observation.NOT_READY, tag=tag, status=status)
    if status.raw != STATUS_READY_IDLE:
        return _diagnose(result, Observation.UNEXPECTED_STATUS, tag=tag, status=status)
    result.add("status", Level.PASS, f"{tag}: chip ready after reset, status {status}")
    return Probe.PASS


def _probe_identity(radio: CC1101, result: StageResult, tag: str, reads: int) -> Probe:
    counts: dict[tuple[int, int], int] = {}
    for _ in range(reads):
        identity = radio.identity()
        counts[identity] = counts.get(identity, 0) + 1
    if len(counts) > 1:
        top = ", ".join(
            f"(0x{part:02X},0x{version:02X})x{count}"
            for (part, version), count in sorted(counts.items(), key=lambda item: -item[1])[:4]
        )
        return _diagnose(result, Observation.UNSTABLE_IDENTITY, tag=tag, reads=reads, top=top)
    part, version = next(iter(counts))
    if (part, version) == (STATUS_READY_IDLE, STATUS_READY_IDLE):
        return _diagnose(result, Observation.MOSI_LOW, tag=tag)
    if part != EXPECTED_PARTNUM:
        return _diagnose(result, Observation.WRONG_PART, tag=tag, part=part, version=version)
    _report_version(result, tag, version, reads)
    return Probe.PASS


def _report_version(result: StageResult, tag: str, version: int, reads: int) -> None:
    if version in KNOWN_VERSIONS:
        result.add(
            "identity",
            Level.PASS,
            f"{tag}: PARTNUM 0x{EXPECTED_PARTNUM:02X} VERSION 0x{version:02X} "
            f"({KNOWN_VERSIONS[version]}), stable x{reads}",
        )
    else:
        result.add(
            "identity",
            Level.PASS,
            f"{tag}: PARTNUM 0x{EXPECTED_PARTNUM:02X} VERSION 0x{version:02X} "
            f"(unrecognised; clone silicon?), stable x{reads}",
        )
        result.add("version", Level.WARN, f"unrecognised VERSION 0x{version:02X}", next_step="note it in the journal")


def _probe_readback(radio: CC1101, result: StageResult, tag: str) -> Probe:
    bad = []
    for pattern in READBACK_PATTERNS:
        radio.write_reg(Reg.ADDR, pattern)
        if (got := radio.read_reg(Reg.ADDR)) != pattern:
            bad.append(f"0x{pattern:02X}->0x{got:02X}")
    radio.strobe(Strobe.SRES)
    if bad:
        result.add(
            "readback",
            Level.FAIL,
            f"{tag}: writes don't stick while reads work: {', '.join(bad[:6])}",
            cause="intermittent SI (MOSI) contact or marginal SPI timing",
            next_step="reseat SI (pin 19); lower --hz",
        )
        return Probe.FAIL
    result.add("readback", Level.PASS, f"{tag}: write/readback OK for {len(READBACK_PATTERNS)} patterns")
    return Probe.PASS


def _probe_chip(rig: Rig, cs: int, hz: int, result: StageResult, reads: int | None = None) -> Probe:
    """Status, identity and write/readback on one chip-select; checks are recorded on ``result``."""
    tag = f"CE{cs} @ {hz // 1000} kHz"
    radio = rig.radio(cs, hz)
    outcome = _probe_status(radio, rig, result, tag)
    if outcome is Probe.PASS:
        outcome = _probe_identity(radio, result, tag, rig.cfg.thresholds.identity_reads if reads is None else reads)
    if outcome is Probe.PASS:
        outcome = _probe_readback(radio, result, tag)
    return outcome


def _explain_undriven(rig: Rig, result: StageResult) -> None:
    """MISO reads a constant: decide between chip-select, SPI wiring, and power using independent evidence."""
    cs, hz = rig.cfg.wiring.cs, rig.cfg.wiring.spi_hz
    level = rig.radio(cs, hz).status().raw
    alive = _gdo0_clock_alive(rig)
    other = 1 - cs
    if _probe_chip(rig, other, hz, StageResult("spi", "")) is Probe.PASS:
        result.add(
            "chip_select",
            Level.FAIL,
            f"nothing answers on CE{cs}, but a CC1101 answers on CE{other}",
            cause=f"CSn wired to pin {CE_PIN[other]} (CE{other})",
            next_step=f"move CSn to pin {CE_PIN[cs]}, or rerun with --cs {other}",
        )
        return
    clock = {True: "GDO0 shows the crystal clock", False: "no clock on GDO0", None: "GDO0 not checked (no GPIO)"}[alive]
    cause = {
        True: "the chip is powered and clocked, so the fault is on the SPI lines: SO (MISO) open or shorted, "
        "CSn not connected, or SI (MOSI) floating high",
        False: "chip unpowered or crystal dead (no GDO0 clock either), or MISO and GDO0 both unwired",
        None: "SO (MISO) open or shorted, chip unpowered, CSn not connected, or SI (MOSI) floating high",
    }[alive]
    result.add(
        "status",
        Level.FAIL,
        f"CE{cs}: MISO reads a constant 0x{level:02X}: the chip isn't driving it ({clock})",
        cause=cause,
        next_step="check 3.3 V/GND at the module; continuity SO -> pin 21, SI -> pin 19, CSn -> pin 24",
        evidence={"miso_level": f"0x{level:02X}", "gdo0_clock": alive},
    )


def stage_spi(rig: Rig) -> StageResult:
    """SPI link and chip identity. No RF."""
    result = StageResult(
        "spi",
        "SPI link and chip identity (no RF)",
        confirmation="the CC1101 is powered, identified, and SPI reads/writes are reliable",
        required=frozenset({"status", "identity", "readback"}),
    )
    with radio_errors(result):
        outcome = _probe_chip(rig, rig.cfg.wiring.cs, rig.cfg.wiring.spi_hz, result)
        if outcome is Probe.UNDRIVEN:
            _explain_undriven(rig, result)
        elif outcome is Probe.PASS:
            alive = _gdo0_clock_alive(rig)
            if alive is not None:
                result.add(
                    "gdo0_clock",
                    Level.INFO,
                    f"GDO0 clock {'seen' if alive else 'NOT seen'} (the gdo stage checks GDO wiring)",
                )
            if rig.cfg.wiring.fast_hz:
                _check_fast_clock(rig, result)
    return result


def _check_fast_clock(rig: Rig, result: StageResult) -> None:
    fast = StageResult("spi", "")
    if _probe_chip(rig, rig.cfg.wiring.cs, rig.cfg.wiring.fast_hz, fast) is Probe.PASS:
        result.add("fast", Level.PASS, f"also reliable at {rig.cfg.wiring.fast_hz // 1000} kHz SPI clock")
    else:
        result.add(
            "fast",
            Level.WARN,
            f"reliable at {rig.cfg.wiring.spi_hz // 1000} kHz but not at {rig.cfg.wiring.fast_hz // 1000} kHz",
            cause="signal integrity: long or loose leads",
            next_step="shorten leads, or keep the low clock (fine at 2400 baud)",
        )
    rig.radio(rig.cfg.wiring.cs, rig.cfg.wiring.spi_hz)  # leave the transport at the bring-up clock

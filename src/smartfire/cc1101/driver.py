# SPDX-License-Identifier: GPL-3.0-or-later
"""Thin CC1101 driver over an SPI transport.

Design goals: every SPI transaction's chip status byte is decoded and kept in a bounded trace (so
diagnostics rest on observed state), timing is injectable (so the simulator can run it on any
machine), and datasheet errata are handled explicitly. It knows nothing about Proflame 2 frames:
``transmit`` sends bytes, ``receive`` returns bytes.
"""

from __future__ import annotations

import itertools
import math
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Protocol

from ..bus.spi import SpiTransport, TransportError
from .registers import (
    CONFIG_REG_LAST,
    FIFO,
    FIFO_SIZE,
    FSCAL1_LOCK_FAILED,
    MAX_PACKET_BYTES,
    PATABLE,
    RSSI_OFFSET_DB,
    VOLATILE_STATUS,
    ChipStatus,
    FifoStatus,
    MainRadioState,
    MarcState,
    Reg,
    Rssi,
    Status,
    Strobe,
    byte_value,
    marc_name,
    spi_header,
)


class DriverTiming(Protocol):
    """Host timing supplied by the application; the chip has no bring-up defaults."""

    @property
    def state_poll_s(self) -> float:
        """Interval between radio state reads, in seconds."""
        ...

    @property
    def state_timeout_s(self) -> float:
        """Time allowed for a radio state transition, in seconds."""
        ...

    @property
    def tx_poll_s(self) -> float:
        """Interval between TX FIFO checks, in seconds."""
        ...

    @property
    def tx_extra_timeout_s(self) -> float:
        """Extra time beyond the expected TX airtime, in seconds."""
        ...

    @property
    def rx_poll_s(self) -> float:
        """Interval between RX FIFO checks, in seconds."""
        ...

    @property
    def rssi_every_s(self) -> float:
        """Interval between RX signal strength samples, in seconds."""
        ...

    @property
    def stable_read_attempts(self) -> int:
        """Maximum status reads to obtain two consecutive matching values."""
        ...


class TransferPhase(Enum):
    """Observable phases of one bounded transmit or receive operation."""

    CALIBRATE = auto()
    LOAD = auto()
    KEY = auto()
    REFILL = auto()
    DRAIN = auto()
    PREPARE = auto()
    LISTEN = auto()
    RECOVER = auto()
    STOP = auto()


_ERROR_STATES: dict[int, Strobe] = {MarcState.TXFIFO_UNDERFLOW: Strobe.SFTX, MarcState.RXFIFO_OVERFLOW: Strobe.SFRX}


class CC1101Error(RuntimeError):
    """Base class; ``trace`` holds the most recent transactions for diagnosis."""

    def __init__(self, message: str, trace: Iterable[TraceEntry] = ()) -> None:
        super().__init__(message)
        self.trace = list(trace)


class ChipNotReadyError(CC1101Error):
    """CHIP_RDYn did not clear: crystal not running, no power, or no SPI link."""


class StateTimeoutError(CC1101Error):
    """The radio state machine did not reach the expected state in time."""


class TxUnderflowError(CC1101Error):
    """The TX FIFO ran empty before the packet ended: host refill too slow."""


class CalibrationError(CC1101Error):
    """Synthesizer calibration failed; transmitting could land off-frequency, so TX is refused."""


@dataclass(frozen=True)
class TraceEntry:
    """One SPI transaction: monotonic time, operation, bytes sent, bytes received."""

    t: float
    op: str
    tx: tuple[int, ...]
    rx: tuple[int, ...]

    @property
    def status(self) -> ChipStatus:
        """Decode the first received SPI byte as a chip status."""
        return ChipStatus(self.rx[0])


@dataclass(frozen=True)
class RegisterMismatch:
    """A register whose read-back value differs from what was written."""

    reg: int
    wrote: int
    read: int

    def __str__(self) -> str:
        try:
            name = Reg(self.reg).name
        except ValueError:
            name = f"0x{self.reg:02X}"
        return f"{name}: wrote 0x{self.wrote:02X}, read 0x{self.read:02X}"


@dataclass(frozen=True)
class Calibration:
    """Synthesizer calibration registers after SCAL. FSCAL1 was pre-set to the failure value."""

    fscal3: int
    fscal2: int
    fscal1: int
    fscal0: int

    @property
    def ok(self) -> bool:
        """Return whether calibration replaced the failure sentinel."""
        return self.fscal1 != FSCAL1_LOCK_FAILED


@dataclass
class TxReport:
    """What a transmission observably did."""

    payload_bytes: int
    bit_rate_bps: float
    duration_s: float = 0.0
    min_fifo_level: int = FIFO_SIZE
    underflow: bool = False
    stopped_cleanly: bool = True
    states: list[str] = field(default_factory=list)

    @property
    def expected_duration_s(self) -> float:
        """Compute the nominal on-air duration of the queued payload."""
        return self.payload_bytes * 8 / self.bit_rate_bps

    @property
    def reached_tx(self) -> bool:
        """Report whether the observed state trace reached TX."""
        return MarcState.TX.name in self.states

    def note(self, state: int) -> None:
        """Append a radio state only when it differs from the previous observation."""
        name = marc_name(state)
        if not self.states or self.states[-1] != name:
            self.states.append(name)


@dataclass
class RxReport:
    """Raw received bytes plus RSSI samples. ``gap_offsets`` mark data lost to FIFO overflows."""

    data: bytearray = field(default_factory=bytearray)
    duration_s: float = 0.0
    overflows: int = 0
    gap_offsets: list[int] = field(default_factory=list)
    rssi: list[tuple[float, float]] = field(default_factory=list)  # (t_rel, dBm)
    stopped_cleanly: bool = True

    def segments(self) -> list[bytes]:
        """Contiguous stretches of data (never decode across an overflow gap)."""
        bounds = [0, *self.gap_offsets, len(self.data)]
        return [bytes(self.data[begin:end]) for begin, end in itertools.pairwise(bounds) if end > begin]


def rssi_to_dbm(raw: int, offset_db: float = RSSI_OFFSET_DB) -> float:
    """Datasheet section 17.3: two's-complement half-dB steps minus the RSSI offset."""
    return Rssi(raw, offset_db).dbm


def _check_config_addr(addr: int) -> None:
    if not 0 <= addr <= CONFIG_REG_LAST:
        raise ValueError(f"0x{addr:02X} is not a configuration register (0x30-0x3D would be strobes)")


def _check_burst_addr(addr: int) -> None:
    if not (0 <= addr <= CONFIG_REG_LAST or addr in (PATABLE, FIFO)):
        raise ValueError(f"0x{addr:02X} is not burst-accessible (configuration registers, PATABLE, FIFO)")


class CC1101:
    """A CC1101 behind an SPI transport. Not thread-safe: one owner (ADR 0002)."""

    def __init__(
        self,
        spi: SpiTransport,
        *,
        timing: DriverTiming,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        trace_len: int = 1024,
    ) -> None:
        self.spi = spi
        self.timing = timing
        self.phase: TransferPhase | None = None
        self._clock = clock
        self._sleep = sleep
        self.trace: deque[TraceEntry] = deque(maxlen=trace_len)

    # --- raw access ------------------------------------------------------------------
    def _xfer(self, op: str, data: list[int]) -> list[int]:
        try:
            rx = self.spi.xfer(data)
        except OSError as exc:
            raise TransportError(
                f"SPI {op} failed: {exc}", "rerun the ladder (spi, gdo, configure); check SPI wiring"
            ) from exc
        self.trace.append(TraceEntry(self._clock(), op, tuple(data), tuple(rx)))
        if len(rx) != len(data):
            raise TransportError(
                f"SPI {op} returned {len(rx)} of {len(data)} expected bytes",
                "rerun the ladder (spi, gdo, configure); check SPI wiring",
            )
        return rx

    def strobe(self, cmd: Strobe, *, before_strobe: Callable[[], None] | None = None) -> ChipStatus:
        """Send a command strobe, with an optional final check before the SPI write."""
        cmd = Strobe(cmd)
        if before_strobe is not None:
            before_strobe()
        return ChipStatus(self._xfer(cmd.name, [int(cmd)])[0])

    def status(self) -> ChipStatus:
        """Status byte via SNOP (write-mode header: FIFO field = TX FIFO free bytes)."""
        return self.strobe(Strobe.SNOP)

    def read_reg(self, reg: int) -> int:
        """Read one configuration register (0x00-0x2E only)."""
        _check_config_addr(reg)
        return self._xfer("read", [spi_header(reg, read=True), 0])[1]

    def write_reg(self, reg: int, value: int) -> ChipStatus:
        """Write one configuration register (0x00-0x2E only)."""
        _check_config_addr(reg)
        return ChipStatus(self._xfer("write", [reg, byte_value(value)])[0])

    def read_burst(self, addr: int, length: int) -> bytes:
        """Burst-read configuration registers, PATABLE, or the RX FIFO."""
        _check_burst_addr(addr)
        return bytes(self._xfer("read_burst", [spi_header(addr, read=True, burst=True)] + [0] * length)[1:])

    def write_burst(self, addr: int, data: bytes) -> ChipStatus:
        """Burst-write configuration registers, PATABLE, or the TX FIFO."""
        _check_burst_addr(addr)
        return ChipStatus(self._xfer("write_burst", [spi_header(addr, burst=True), *data])[0])

    def read_status_reg(self, reg: Status) -> int:
        """Read a status register. Volatile ones are re-read until two reads agree (errata)."""
        reg = Status(reg)
        value = self._xfer("status", [spi_header(reg, read=True, burst=True), 0])[1]
        if reg not in VOLATILE_STATUS:
            return value
        for _ in range(self.timing.stable_read_attempts):
            again = self._xfer("status", [spi_header(reg, read=True, burst=True), 0])[1]
            if again == value:
                return value
            value = again
        return value  # still changing (e.g. RSSI during reception): the last read is the best estimate

    # --- state ----------------------------------------------------------------------
    def reset(self, timeout_s: float | None = None) -> ChipStatus:
        """SRES, then wait for CHIP_RDYn to clear. Raises ChipNotReadyError."""
        timeout_s = self.timing.state_timeout_s if timeout_s is None else timeout_s
        self.strobe(Strobe.SRES)
        deadline = self._clock() + timeout_s
        status = self.status()
        while not status.ready and (remaining := deadline - self._clock()) > 0:
            self._sleep(min(self.timing.state_poll_s, remaining))
            status = self.status()
        if not status.ready:
            raise ChipNotReadyError(f"CHIP_RDYn still set {timeout_s * 1000:.0f} ms after SRES: {status}", self.trace)
        return status

    def identity(self) -> tuple[int, int]:
        """(PARTNUM, VERSION)."""
        return self.read_status_reg(Status.PARTNUM), self.read_status_reg(Status.VERSION)

    def marcstate(self) -> int:
        """Main radio control state (MarcState value)."""
        return MainRadioState.from_register(self.read_status_reg(Status.MARCSTATE)).code

    def wait_marcstate(self, accept: AbstractSet[int], timeout_s: float, poll_s: float | None = None) -> int:
        """Poll MARCSTATE until it is in ``accept``. Raises StateTimeoutError with the trace."""
        poll_s = self.timing.state_poll_s if poll_s is None else poll_s
        deadline = self._clock() + timeout_s
        state = self.marcstate()
        while state not in accept and (remaining := deadline - self._clock()) > 0:
            self._sleep(min(poll_s, remaining))
            state = self.marcstate()
        if state not in accept:
            wanted = ", ".join(marc_name(state) for state in sorted(accept))
            raise StateTimeoutError(
                f"MARCSTATE {marc_name(state)} after {timeout_s * 1000:.0f} ms; wanted {wanted}", self.trace
            )
        return state

    def idle(self, timeout_s: float | None = None) -> None:
        """Go to IDLE from any state. FIFO error states only exit via a flush (datasheet 10.4)."""
        self.strobe(Strobe.SIDLE)
        flush = _ERROR_STATES.get(self.marcstate())
        if flush is not None:
            self.strobe(flush)
        self.wait_marcstate({MarcState.IDLE}, self.timing.state_timeout_s if timeout_s is None else timeout_s)

    def _stop_quietly(self, flush: Strobe) -> bool:
        """Best-effort return to IDLE for cleanup paths; never raises. True if IDLE was confirmed."""
        try:
            self.strobe(Strobe.SIDLE)
            self.strobe(flush)
            self.wait_marcstate({MarcState.IDLE}, self.timing.state_timeout_s)
        except (CC1101Error, TransportError, OSError):
            return False
        return True

    # --- configuration ------------------------------------------------------------------
    def configure(self, regs: Mapping[int, int], patable: bytes | None = None) -> list[RegisterMismatch]:
        """Write registers (and PATABLE) from IDLE, read every one back, return any mismatches."""
        self.idle()
        for reg, value in sorted(regs.items()):
            self.write_reg(reg, value)
        if patable is not None:
            self.write_burst(PATABLE, patable)
        mismatches = [
            RegisterMismatch(reg, value, got)
            for reg, value in sorted(regs.items())
            if (got := self.read_reg(reg)) != value
        ]
        if patable is not None:
            got_pa = self.read_burst(PATABLE, len(patable))
            mismatches += [
                RegisterMismatch(PATABLE, wrote, read)
                for wrote, read in zip(patable, got_pa, strict=True)
                if wrote != read
            ]
        return mismatches

    def calibrate(self, timeout_s: float | None = None) -> Calibration:
        """Calibrate the synthesizer from IDLE.

        FSCAL1 is first set to the failure value 0x3F, so a calibration that doesn't run, or fails,
        can't read as success ("diagnose on observed state, never on the absence of an error").
        """
        self.idle()
        self.write_reg(Reg.FSCAL1, FSCAL1_LOCK_FAILED)
        sentinel = self.read_reg(Reg.FSCAL1)
        if sentinel != FSCAL1_LOCK_FAILED:
            raise CalibrationError(
                f"FSCAL1 sentinel readback differs (read 0x{sentinel:02X}, expected 0x{FSCAL1_LOCK_FAILED:02X})",
                self.trace,
            )
        self.strobe(Strobe.SCAL)
        self.wait_marcstate({MarcState.IDLE}, self.timing.state_timeout_s if timeout_s is None else timeout_s)
        return Calibration(
            self.read_reg(Reg.FSCAL3), self.read_reg(Reg.FSCAL2), self.read_reg(Reg.FSCAL1), self.read_reg(Reg.FSCAL0)
        )

    def set_gdo(self, pin: int, config: int) -> None:
        """Configure GDO0, GDO1 or GDO2 (IOCFGx)."""
        regs = {0: Reg.IOCFG0, 1: Reg.IOCFG1, 2: Reg.IOCFG2}
        if pin not in regs:
            raise ValueError(f"no GDO{pin}; valid pins are 0, 1, 2")
        self.write_reg(regs[pin], config)

    def rssi_dbm(self) -> float:
        """Current RSSI in dBm (meaningful in RX)."""
        return rssi_to_dbm(self.read_status_reg(Status.RSSI))

    # --- transmit ------------------------------------------------------------------------
    def transmit(
        self,
        payload: bytes,
        bit_rate_bps: float,
        *,
        poll_s: float | None = None,
        extra_timeout_s: float | None = None,
        before_key: Callable[[float], None] | None = None,
        before_strobe: Callable[[], None] | None = None,
    ) -> TxReport:
        """Send one fixed-length packet (<= 255 bytes), refilling the 64-byte FIFO as it drains.

        Assumes a TX profile is configured (fixed packet length, no preamble/sync). Refuses to key the
        transmitter unless a fresh synthesizer calibration verifiably succeeded. Raises
        CalibrationError, TxUnderflowError or StateTimeoutError (with the trace); cleanup always
        tries to return the radio to IDLE. The pre-key guard receives the TX time budget.
        The pre-strobe guard can veto STX immediately before the SPI write.
        """
        if not 0 < len(payload) <= MAX_PACKET_BYTES:
            raise ValueError(f"payload must be 1..{MAX_PACKET_BYTES} bytes")
        if not (math.isfinite(bit_rate_bps) and bit_rate_bps > 0):
            raise ValueError("bit_rate_bps must be a positive finite number")
        report = TxReport(len(payload), bit_rate_bps)
        self.phase = TransferPhase.CALIBRATE
        cal = self.calibrate()
        if not cal.ok:
            raise CalibrationError(
                f"synthesizer calibration failed (FSCAL1=0x{cal.fscal1:02X}); not transmitting", self.trace
            )
        self.phase = TransferPhase.LOAD
        self.strobe(Strobe.SFTX)
        self.write_reg(Reg.PKTLEN, len(payload))
        sent = self._refill(payload, 0, level=0)
        poll_s = self.timing.tx_poll_s if poll_s is None else poll_s
        extra_timeout_s = self.timing.tx_extra_timeout_s if extra_timeout_s is None else extra_timeout_s
        t_start = self._clock()
        budget_s = report.expected_duration_s + extra_timeout_s
        try:
            if before_key is not None:
                before_key(budget_s)
            self.phase = TransferPhase.KEY
            self.strobe(Strobe.STX, before_strobe=before_strobe)
            self._run_tx(payload, sent, report, t_start + budget_s, poll_s)
        finally:
            self.phase = TransferPhase.STOP
            report.duration_s = self._clock() - t_start
            self._finish_transmit(report)
        return report

    def _finish_transmit(self, report: TxReport) -> None:
        cleanup_needed = True
        try:
            cleanup_needed = report.underflow or not report.reached_tx or self.marcstate() != MarcState.IDLE
        finally:
            # A failing state read must not prevent the independent IDLE/flush attempt.
            if cleanup_needed:
                report.stopped_cleanly = self._stop_quietly(Strobe.SFTX)

    def _refill(self, payload: bytes, sent: int, level: int) -> int:
        """Top up the TX FIFO from ``payload[sent:]`` given the current FIFO ``level``; return new ``sent``."""
        room = FIFO_SIZE - level
        if sent >= len(payload) or room <= 0:
            return sent
        chunk = payload[sent : sent + room]
        self.write_burst(FIFO, chunk)
        return sent + len(chunk)

    def _run_tx(self, payload: bytes, sent: int, report: TxReport, deadline: float, poll_s: float) -> None:
        while True:
            state = self.marcstate()
            report.note(state)
            if state == MarcState.TXFIFO_UNDERFLOW:
                report.underflow = True
                raise TxUnderflowError(f"TX FIFO underflow after {sent}/{len(payload)} bytes queued", self.trace)
            if state == MarcState.IDLE and sent >= len(payload) and report.reached_tx:
                return
            if self._clock() >= deadline:
                raise StateTimeoutError(f"TX did not complete in time (states seen: {report.states})", self.trace)
            level = FifoStatus.from_register(self.read_status_reg(Status.TXBYTES)).count
            self.phase = TransferPhase.REFILL if sent < len(payload) else TransferPhase.DRAIN
            if state == MarcState.TX and sent < len(payload):  # headroom while refilling is what matters
                report.min_fifo_level = min(report.min_fifo_level, level)
            sent = self._refill(payload, sent, level)
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise StateTimeoutError(f"TX did not complete in time (states seen: {report.states})", self.trace)
            self._sleep(min(poll_s, remaining))

    # --- receive -------------------------------------------------------------------------
    def receive(
        self,
        duration_s: float,
        *,
        poll_s: float | None = None,
        rssi_every_s: float | None = None,
        on_data: Callable[[bytes], None] | None = None,
        on_gap: Callable[[], None] | None = None,
        stop_on_rssi: Callable[[float, float], bool] | None = None,
    ) -> RxReport:
        """Stream raw RX FIFO bytes for ``duration_s`` (infinite-length RX profile assumed).

        Per errata, the last FIFO byte is never read while receiving. On overflow (reception has
        halted) the FIFO is drained, the gap is recorded, and RX restarts. An optional
        RSSI callback can end reception early, after queued samples have been read.
        """
        poll_s = self.timing.rx_poll_s if poll_s is None else poll_s
        rssi_every_s = self.timing.rssi_every_s if rssi_every_s is None else rssi_every_s
        self.phase = TransferPhase.PREPARE
        report = RxReport()
        self.idle()
        self.strobe(Strobe.SFRX)
        t0 = self._clock()
        try:
            self.strobe(Strobe.SRX)
            self.wait_marcstate({MarcState.RX}, self.timing.state_timeout_s)
            t0 = self._clock()
            next_rssi = t0
            self.phase = TransferPhase.LISTEN
            while (now := self._clock()) - t0 < duration_s:
                if now >= next_rssi:
                    sample = (now - t0, self.rssi_dbm())
                    report.rssi.append(sample)
                    if stop_on_rssi is not None and stop_on_rssi(*sample):
                        self._drain_rx(report, on_data, on_gap)
                        break
                    next_rssi = now + rssi_every_s
                if self._drain_rx(report, on_data, on_gap):
                    continue
                self._sleep(poll_s)
        finally:
            self.phase = TransferPhase.STOP
            report.duration_s = self._clock() - t0
            report.stopped_cleanly = self._stop_quietly(Strobe.SFRX)
        return report

    def _take(self, count: int, report: RxReport, on_data: Callable[[bytes], None] | None) -> None:
        if count <= 0:
            return
        chunk = self.read_burst(FIFO, count)
        report.data += chunk
        if on_data is not None:
            on_data(chunk)

    def _drain_rx(
        self,
        report: RxReport,
        on_data: Callable[[bytes], None] | None,
        on_gap: Callable[[], None] | None,
    ) -> bool:
        """Drain available bytes; report whether overflow recovery requires an immediate poll."""
        fifo = FifoStatus.from_register(self.read_status_reg(Status.RXBYTES))
        count = fifo.count
        if fifo.error:
            self.phase = TransferPhase.RECOVER
            self._take(count, report, on_data)  # halted: every byte is safe to read
            report.overflows += 1
            report.gap_offsets.append(len(report.data))
            if on_gap is not None:
                on_gap()
            self.strobe(Strobe.SFRX)
            self.strobe(Strobe.SRX)
            self.phase = TransferPhase.LISTEN
            return True
        if count > 1:
            self._take(count - 1, report, on_data)
        return False

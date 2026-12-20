# SPDX-License-Identifier: GPL-3.0-or-later
"""Simulated CC1101 on a virtual clock, with injectable wiring and chip faults.

It emulates the SPI protocol (header byte, status byte, registers, strobes, FIFOs), the parts of the
radio state machine the driver uses (calibration, TX draining at the configured data rate with
underflow, RX filling with overflow), RSSI, and the GDO pins. Its purpose is to test the driver and,
above all, the diagnostics' ability to tell faults apart, on any machine. Where real silicon is less
forgiving than a naive model, the simulator follows the silicon (see each fault).

Wiring faults model what the chip and the Pi actually see: an undriven MISO reads the Pi's default
pull-down (0); with MOSI stuck low every header byte reads as 0 (a write to IOCFG2), so the
chip answers every byte with its status byte.
"""

from __future__ import annotations

import random
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ..cc1101.registers import (
    BITS_PER_BYTE,
    BYTE_MASK,
    CHANBW_E,
    CHANBW_M,
    CHIP_FIFO_COUNT,
    CURRENT_VERSION,
    DRATE_E,
    EXPECTED_PARTNUM,
    FIFO,
    FIFO_SIZE,
    FSCAL1_LOCK_FAILED,
    GDO_INVERSION,
    GDO_SIGNAL,
    LENGTH_CONFIG,
    MARC_CHIP_STATES,
    PATABLE,
    PATABLE_LENGTH,
    RESET_PATABLE,
    RESET_VALUES,
    SIMULATED_CALIBRATION_RESULT,
    SPI_ADDRESS,
    SPI_BURST,
    SPI_READ,
    STATUS_ADDRESS_MAX,
    STATUS_ADDRESS_MIN,
    VOLATILE_STATUS,
    XOSC_HZ,
    ChipState,
    Gdo,
    LengthConfig,
    MarcState,
    Reg,
    Status,
    Strobe,
    encode_chip_status,
    encode_fifo_status,
    encode_rssi,
)
from ..cc1101.settings import bandwidth_from_registers, data_rate_from_registers, frequency_from_word

SPI_FAULTS = frozenset(
    {
        "absent",  # nothing answering on this chip-select (CSn elsewhere, or no chip/power)
        "miso_open",  # SO not connected: the Pi reads its pull-down
        "miso_low",  # SO shorted to ground
        "mosi_low",  # SI open/pulled low: chip sees 0 for every byte
        "mosi_high",  # SI floating high: chip sees 0xFF for every byte
        "no_xtal",  # crystal not running: CHIP_RDYn stays high
        "noisy_fast",  # signal integrity: bit errors above 1 MHz SCLK
        "no_lock",  # synthesizer can't calibrate: FSCAL1=0x3F, yet TX/RX still start (like silicon)
        "drop_calibration_sentinel",  # leave the previous FSCAL1 value in place
        "status_glitch",  # volatile status reads are sometimes wrong (errata: read until two agree)
        "rx_last_byte_dup",  # reading the last RX FIFO byte during RX corrupts the stream (errata)
    }
)
GPIO_FAULTS = frozenset({"gdo0_open", "gdo2_open", "gdo_swapped"})

CAL_TIME_S = 0.0008  # ~calibration time (datasheet ~721 us)
SPI_OVERHEAD_S = 20e-6  # per-transaction host overhead in the virtual clock
GLITCH_PROBABILITY = 0.3
NOISY_SCLK_HZ = 1_000_000
UNDRIVEN_MISO_PI = 0  # BCM GPIO9 defaults to pull-down


@dataclass
class SimClock:
    """Virtual monotonic clock; ``sleep`` advances it."""

    now: float = 0.0

    def __call__(self) -> float:
        """Return the current virtual monotonic time."""
        return self.now

    def sleep(self, dt: float) -> None:
        """Advance the virtual clock by the requested nonnegative interval."""
        self.now += max(dt, 0.0)


def _quiet_air(_t: float, _f: float) -> float:
    return -100.0


@dataclass
class SimulatedCC1101:
    """Implements the SpiTransport protocol. Pass ``clock`` and ``clock.sleep`` to the driver."""

    faults: set[str] = field(default_factory=set)
    version: int = CURRENT_VERSION
    clock: SimClock = field(default_factory=SimClock)
    speed_hz: int = 500_000
    rssi_fn: Callable[[float, float], float] = _quiet_air  # (time_s, frequency_hz) -> dBm
    undriven_miso: int = UNDRIVEN_MISO_PI
    seed: int = 1

    def __post_init__(self) -> None:
        unknown = set(self.faults) - SPI_FAULTS - GPIO_FAULTS
        if unknown:
            raise ValueError(f"unknown faults {sorted(unknown)}")
        self._rng = random.Random(self.seed)
        self.regs: dict[int, int] = {}
        self.patable = bytearray(PATABLE_LENGTH)
        self.tx_fifo: deque[int] = deque()
        self.rx_fifo: deque[int] = deque()
        self.on_air_rx: deque[int] = deque()  # bytes "arriving" while in RX
        self.transmitted = bytearray()  # bytes that went out on air
        self.last_byte_reads_in_rx = 0  # errata violations observed
        self.marc = MarcState.IDLE
        self._pending: tuple[float, MarcState] | None = None  # (time, next state) after calibration
        self._last = self.clock.now
        self._bit_acc = 0.0
        self._tx_sent = 0
        self._corrupt_next_rx = False
        self._clk_toggle = 0
        self._activity_until = -1.0  # on-air energy (a burst) is present until this time
        self._power_on_reset()

    # --- helpers --------------------------------------------------------------------
    def _power_on_reset(self) -> None:
        self.regs = {int(register): value for register, value in RESET_VALUES.items()}
        self.patable[:] = RESET_PATABLE
        self.tx_fifo.clear()
        self.rx_fifo.clear()
        self.marc = MarcState.IDLE
        self._pending = None

    @property
    def frequency_hz(self) -> float:
        """Return the carrier frequency represented by the current registers."""
        word = int.from_bytes(bytes(self.regs[register] for register in (Reg.FREQ2, Reg.FREQ1, Reg.FREQ0)), "big")
        return frequency_from_word(word, XOSC_HZ)

    @property
    def data_rate_bps(self) -> float:
        """Return the modem bit rate represented by the current registers."""
        rate_exponent = DRATE_E.decode(self.regs[Reg.MDMCFG4])
        rate_mantissa = self.regs[Reg.MDMCFG3]
        return data_rate_from_registers(rate_exponent, rate_mantissa, XOSC_HZ)

    @property
    def channel_bandwidth_hz(self) -> float:
        """Return the channel filter bandwidth represented by the current registers."""
        cfg = self.regs[Reg.MDMCFG4]
        return bandwidth_from_registers(CHANBW_E.decode(cfg), CHANBW_M.decode(cfg), XOSC_HZ)

    def _ready(self) -> bool:
        return "no_xtal" not in self.faults

    def _status_byte(self, *, read: bool) -> int:
        state = MARC_CHIP_STATES.get(self.marc, ChipState.CALIBRATE)
        available = len(self.rx_fifo) if read else FIFO_SIZE - len(self.tx_fifo)
        return encode_chip_status(ready=self._ready(), state=state, fifo=min(available, CHIP_FIFO_COUNT.mask))

    def schedule_rx(self, data: bytes) -> None:
        """Queue bytes that will arrive over the air while the radio is in RX."""
        self.on_air_rx.extend(data)

    def air_active(self, timestamp: float) -> bool:
        """True while a scheduled transmission is being received (drives simulated RSSI)."""
        return timestamp < self._activity_until

    # --- time evolution -------------------------------------------------------------
    def _advance(self) -> None:
        now = self.clock.now
        dt, self._last = now - self._last, now
        if self._pending and now >= self._pending[0]:
            dt = now - self._pending[0]  # only time spent in the new state counts
            self.marc = self._pending[1]
            self._pending = None
            self._bit_acc = 0.0
        if self.marc == MarcState.TX:
            self._advance_tx(dt)
        elif self.marc == MarcState.RX:
            self._advance_rx(dt, now)

    def _advance_tx(self, dt: float) -> None:
        self._bit_acc += dt * self.data_rate_bps
        pktlen = self.regs[Reg.PKTLEN]
        while self._bit_acc >= BITS_PER_BYTE:
            self._bit_acc -= BITS_PER_BYTE
            if not self.tx_fifo:
                self.marc = MarcState.TXFIFO_UNDERFLOW
                return
            self.transmitted.append(self.tx_fifo.popleft())
            self._tx_sent += 1
            if LENGTH_CONFIG.decode(self.regs[Reg.PKTCTRL0]) == LengthConfig.FIXED and self._tx_sent >= pktlen:
                self.marc = MarcState.IDLE  # TXOFF_MODE = IDLE
                return

    def _advance_rx(self, dt: float, now: float) -> None:
        self._bit_acc += dt * self.data_rate_bps
        while self._bit_acc >= BITS_PER_BYTE:
            self._bit_acc -= BITS_PER_BYTE
            byte = self.on_air_rx.popleft() if self.on_air_rx else 0
            if byte:
                self._activity_until = now + 0.03
            if self._corrupt_next_rx:
                byte ^= BYTE_MASK  # the errata's symptom: a corrupted/duplicated byte in the stream
                self._corrupt_next_rx = False
            self.rx_fifo.append(byte)
            if len(self.rx_fifo) > FIFO_SIZE:
                self.rx_fifo.pop()
                self.marc = MarcState.RXFIFO_OVERFLOW
                return

    def _strobe(self, cmd: int) -> None:
        if cmd == Strobe.SRES:
            self._power_on_reset()
        elif cmd == Strobe.SIDLE:
            if self.marc not in (MarcState.TXFIFO_UNDERFLOW, MarcState.RXFIFO_OVERFLOW):  # only a flush exits these
                self.marc, self._pending = MarcState.IDLE, None
        elif cmd == Strobe.SCAL and self.marc == MarcState.IDLE:
            if "no_lock" not in self.faults:
                self.regs[Reg.FSCAL1] = SIMULATED_CALIBRATION_RESULT  # a plausible VCO coarse-tuning result
            self.marc = MarcState.MANCAL
            self._pending = (self.clock.now + CAL_TIME_S, MarcState.IDLE)
        elif cmd in (Strobe.STX, Strobe.SRX) and self.marc in (MarcState.IDLE, MarcState.FSTXON, MarcState.RX):
            self.marc = MarcState.STARTCAL
            target = MarcState.TX if cmd == Strobe.STX else MarcState.RX
            self._pending = (self.clock.now + CAL_TIME_S, target)  # silicon proceeds even without lock
            self._tx_sent = 0
        elif cmd == Strobe.SFTX and self.marc in (MarcState.IDLE, MarcState.TXFIFO_UNDERFLOW):
            self.tx_fifo.clear()
            self.marc = MarcState.IDLE
        elif cmd == Strobe.SFRX and self.marc in (MarcState.IDLE, MarcState.RXFIFO_OVERFLOW):
            self.rx_fifo.clear()
            self.marc = MarcState.IDLE

    def _read_status_reg(self, addr: int) -> int:
        value = self._status_value(addr)
        if "status_glitch" in self.faults and addr in VOLATILE_STATUS and self._rng.random() < GLITCH_PROBABILITY:
            return self._rng.randrange(256)
        return value

    def _status_value(self, addr: int) -> int:
        values: dict[int, Callable[[], int]] = {
            Status.PARTNUM: lambda: EXPECTED_PARTNUM,
            Status.VERSION: lambda: self.version,
            Status.MARCSTATE: lambda: int(self.marc),
            Status.TXBYTES: lambda: encode_fifo_status(
                len(self.tx_fifo), error=self.marc == MarcState.TXFIFO_UNDERFLOW
            ),
            Status.RXBYTES: lambda: encode_fifo_status(len(self.rx_fifo), error=self.marc == MarcState.RXFIFO_OVERFLOW),
            Status.RSSI: self._rssi_register,
        }
        return values.get(addr, lambda: 0)()

    def _rssi_register(self) -> int:
        dbm = self.rssi_fn(self.clock.now, self.frequency_hz) if self.marc == MarcState.RX else -110.0
        return encode_rssi(dbm)

    def _read_fifo(self, count: int) -> list[int]:
        out = []
        for _ in range(count):
            out.append(self.rx_fifo.popleft() if self.rx_fifo else 0)
            if not self.rx_fifo and self.marc == MarcState.RX:
                self.last_byte_reads_in_rx += 1
                if "rx_last_byte_dup" in self.faults:
                    self._corrupt_next_rx = True
        return out

    # --- the chip, as seen through the bus ------------------------------------------------
    def _chip(self, data: Sequence[int]) -> list[int]:
        header = data[0]
        read, burst = bool(SPI_READ.decode(header)), bool(SPI_BURST.decode(header))
        address = SPI_ADDRESS.decode(header)
        status = self._status_byte(read=read)
        payload = list(data[1:])
        if STATUS_ADDRESS_MIN <= address <= STATUS_ADDRESS_MAX:
            if not burst:
                self._strobe(address)
                response = [self._status_byte(read=read) for _ in payload]
            else:
                response = [self._read_status_reg(address) if read else self._status_byte(read=False) for _ in payload]
        elif address == PATABLE:
            response = self._patable_access(payload, read=read)
        elif address == FIFO:
            response = self._fifo_access(payload, read=read)
        else:
            response = self._register_access(address, payload, read=read, burst=burst)
        return [status, *response]

    def _patable_access(self, payload: list[int], *, read: bool) -> list[int]:
        if read:
            return [self.patable[index % PATABLE_LENGTH] for index in range(len(payload))]
        for index, value in enumerate(payload):
            self.patable[index % PATABLE_LENGTH] = value
        return [self._status_byte(read=False) for _ in payload]

    def _fifo_access(self, payload: list[int], *, read: bool) -> list[int]:
        if read:
            return self._read_fifo(len(payload))
        response = []
        for value in payload:
            if len(self.tx_fifo) < FIFO_SIZE:
                self.tx_fifo.append(value)
            response.append(self._status_byte(read=False))
        return response

    def _register_access(self, address: int, payload: list[int], *, read: bool, burst: bool) -> list[int]:
        response = []
        for index, value in enumerate(payload):
            register = address + index if burst else address
            if read:
                response.append(self.regs.get(register, 0) if self._ready() else 0)
            else:
                drop_sentinel = (
                    register == Reg.FSCAL1
                    and value == FSCAL1_LOCK_FAILED
                    and "drop_calibration_sentinel" in self.faults
                )
                if register in self.regs and not drop_sentinel:
                    self.regs[register] = value
                response.append(self._status_byte(read=False))
        return response

    def xfer(self, data: Sequence[int]) -> list[int]:
        """One SPI transaction (SpiTransport protocol)."""
        self.clock.now += SPI_OVERHEAD_S + len(data) * BITS_PER_BYTE / max(self.speed_hz, 1)
        self._advance()
        if self.faults & {"absent", "miso_open"}:
            if "miso_open" in self.faults:
                self._chip(self._as_seen_by_chip(data))  # the chip still acts; nobody hears it
            return [self.undriven_miso] * len(data)
        out = self._chip(self._as_seen_by_chip(data))
        if "miso_low" in self.faults:
            return [0] * len(data)
        if "noisy_fast" in self.faults and self.speed_hz > NOISY_SCLK_HZ:
            out = [byte ^ self._rng.randrange(1, 256) for byte in out]
        return out

    def _as_seen_by_chip(self, data: Sequence[int]) -> list[int]:
        if "mosi_low" in self.faults:
            return [0] * len(data)
        if "mosi_high" in self.faults:
            return [BYTE_MASK] * len(data)
        return list(data)

    def close(self) -> None:
        """SpiTransport protocol; nothing to release."""

    # --- GDO pins -------------------------------------------------------------------------
    def gdo_level(self, pin: int) -> int | None:
        """Level the chip drives on GDO0/GDO2, or None when high-impedance (or unpowered)."""
        if "absent" in self.faults:
            return None
        cfg = self.regs[Reg.IOCFG0 if pin == 0 else Reg.IOCFG2]
        invert, sel = bool(GDO_INVERSION.decode(cfg)), GDO_SIGNAL.decode(cfg)
        if sel == Gdo.HIGH_IMPEDANCE:
            return None
        if sel == Gdo.CLK_XOSC_192:
            if not self._ready():
                return 0
            self._clk_toggle ^= 1
            level = self._clk_toggle
        elif sel == Gdo.CHIP_RDYN:
            level = 0 if self._ready() else 1
        elif sel == Gdo.PLL_LOCK:
            locked = self.marc in (MarcState.RX, MarcState.TX, MarcState.FSTXON) and "no_lock" not in self.faults
            level = int(locked)
        else:  # HW_LOW and anything unmodelled
            level = 0
        return level ^ int(invert)

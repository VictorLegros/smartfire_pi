# SPDX-License-Identifier: GPL-3.0-or-later
"""Own a fireplace radio session and translate driver failures.

Open raises FireplaceError when setup fails. Send raises CommandRejectedError
for invalid states and reports transport failures in SendResult. Self-test
reports readback errors in SelfTest.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from typing import Self

from .bus.gpio import GpiodInputs, GpioInputs
from .bus.spi import SpidevTransport, SpiTransport, TransportError
from .cc1101.driver import CC1101, CC1101Error
from .cc1101.registers import EXPECTED_PARTNUM, KNOWN_VERSIONS, PATABLE, MarcState, Reg
from .config import Config
from .proflame2.policy import CommandRejectedError, validate_transmit
from .proflame2.state import FireplaceState
from .radio.errors import FireplaceError
from .radio.lock import RadioLock
from .radio.proflame_radio import ProflameRadio
from .radio.tuning import tx_profile
from .simulation.cc1101 import SimulatedCC1101
from .simulation.gpio import SimGpio
from .store import LearnedRecord

SESSION_CLOSED = "radio session is closed"
TX_CONFIG_READBACK_FAILED = "TX configuration readback failed"
SELF_TEST_REGISTERS = (Reg.FREQ2, Reg.FREQ1, Reg.FREQ0, Reg.MDMCFG4, Reg.MDMCFG3, Reg.PKTCTRL0)


@dataclass(frozen=True)
class SendResult:
    """Report whether a bounded burst was sent and its estimated airtime."""

    sent: bool
    airtime_s: float
    detail: str


@dataclass(frozen=True)
class SelfTest:
    """Report whether the radio passed its readback checks."""

    ok: bool
    detail: str


class Fireplace:
    """Own the chip and its buses until close. Callers serialize access to a session."""

    def __init__(self, chip: CC1101, radio: ProflameRadio, cleanup: ExitStack) -> None:
        self._chip = chip
        self._radio = radio
        self._cleanup = cleanup
        self._closed = False
        self._registers, self._pa = tx_profile(radio.config.radio)

    @classmethod
    @contextmanager
    def open(cls, config: Config, record: LearnedRecord, *, simulate: bool = False) -> Iterator[Self]:
        """Open and configure a locked hardware session, or use the simulated buses."""
        with ExitStack() as cleanup:
            try:
                if record.frequency_hz is not None:
                    config = replace(config, radio=replace(config.radio, frequency_hz=record.frequency_hz))
                wiring = config.wiring
                lines = (wiring.gdo0_line, wiring.gdo2_line)
                clock: Callable[[], float] = time.monotonic
                sleep: Callable[[float], None] = time.sleep
                spi: SpiTransport
                gpio: GpioInputs
                if simulate:
                    simulated = SimulatedCC1101()
                    spi = simulated
                    cleanup.callback(spi.close)
                    gpio = SimGpio(simulated, dict(zip(lines, (0, 2), strict=True)))
                    clock, sleep = simulated.clock, simulated.clock.sleep
                else:
                    lock = RadioLock(require_shared=True)
                    lock.acquire()
                    cleanup.callback(lock.close)
                    spi = SpidevTransport(wiring.bus, wiring.cs, wiring.spi_hz)
                    cleanup.callback(spi.close)
                    gpio = GpiodInputs(lines, wiring.gpiochip)
                cleanup.callback(gpio.close)

                chip = CC1101(spi, timing=config.timing, clock=clock, sleep=sleep)
                cleanup.callback(cls._idle, chip)
                radio = ProflameRadio(
                    lambda: chip,
                    config,
                    profile=record.profile,
                    features=config.features,
                    copies=record.copies,
                    gap_chips=record.gap_chips,
                )
                fireplace = cls(chip, radio, cleanup)
                chip.reset()
                if chip.configure(fireplace._registers, fireplace._pa):
                    raise FireplaceError(TX_CONFIG_READBACK_FAILED)
            except (OSError, TransportError, CC1101Error, ValueError) as exc:
                raise FireplaceError("radio setup failed") from exc
            try:
                yield fireplace
            finally:
                fireplace.close()

    def self_test(self) -> SelfTest:
        """Read identity, IDLE, and a few stable TX settings without keying the radio."""
        if self._closed:
            return SelfTest(ok=False, detail=SESSION_CLOSED)
        try:
            part, version = self._chip.identity()
            if part != EXPECTED_PARTNUM or version not in KNOWN_VERSIONS:
                return SelfTest(ok=False, detail="unexpected chip identity")
            if self._chip.marcstate() != MarcState.IDLE:
                return SelfTest(ok=False, detail="radio is not IDLE")
            if any(self._chip.read_reg(reg) != self._registers[reg] for reg in SELF_TEST_REGISTERS):
                return SelfTest(ok=False, detail=TX_CONFIG_READBACK_FAILED)
            if self._chip.read_burst(PATABLE, len(self._pa)) != self._pa:
                return SelfTest(ok=False, detail="PA table readback failed")
        except (OSError, TransportError, CC1101Error):
            return SelfTest(ok=False, detail="radio readback failed")
        return SelfTest(ok=True, detail="radio readback passed")

    def send(self, state: FireplaceState) -> SendResult:
        """Validate and send one burst. Report failures without exposing raw radio details."""
        if not isinstance(state, FireplaceState):
            raise CommandRejectedError("a FireplaceState is required")
        if self._closed:
            validate_transmit(state, self._radio.features)
            return SendResult(sent=False, airtime_s=0.0, detail=SESSION_CLOSED)
        try:
            report = self._radio.send(state)
        except (OSError, TransportError, FireplaceError):
            return SendResult(sent=False, airtime_s=0.0, detail="radio transmission failed")
        sent = report.reached_tx and report.stopped_cleanly and not report.underflow
        return SendResult(
            sent=sent,
            airtime_s=report.expected_duration_s if sent else 0.0,
            detail="sent" if sent else "TX unconfirmed",
        )

    @staticmethod
    def _idle(chip: CC1101) -> None:
        # An unavailable chip must not keep the buses or the exclusive lock open.
        with suppress(OSError, TransportError, CC1101Error):
            chip.idle()

    def close(self) -> None:
        """Return to IDLE and release the buses and ownership lock."""
        self._closed = True
        self._cleanup.close()

# SPDX-License-Identifier: GPL-3.0-or-later
"""The "rig": hardware (or simulated hardware) that diagnostic stages operate on.

``HardwareRig`` opens spidev/gpiod and asks the operator questions on the terminal. ``SimRig`` puts a
simulated CC1101 (with injected faults) on the bus, simulates a remote being pressed, and answers
prompts itself, so the whole ladder can be rehearsed on any machine. Stages contain no
simulation-specific code.
"""

from __future__ import annotations

import os
import select
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import Any, Self

if os.name == "posix":
    import termios

from ..bus.gpio import GpiodInputs, GpioInputs
from ..bus.spi import SpidevTransport, SpiTransport, TransportError
from ..cc1101.driver import CC1101
from ..config import OPERATOR_POLL_S, Config
from ..proflame2.codec import Frame, burst_chips, bytes_to_bits, chips_to_bytes
from ..proflame2.decoder import find_frames, samples_to_chips
from ..proflame2.layout import CHIP_RATE_BPS, LEVEL_MAX
from ..proflame2.state import FireplaceState
from ..radio.errors import RadioInUseError as RadioInUseError
from ..radio.lock import DEFAULT_RADIO_LOCK_PATH as DEFAULT_RADIO_LOCK_PATH
from ..radio.lock import RadioLock
from ..radio.proflame_radio import ProflameRadio
from ..simulation.cc1101 import GPIO_FAULTS, SPI_FAULTS, UNDRIVEN_MISO_PI, SimulatedCC1101
from ..simulation.gpio import SimGpio
from ..simulation.scenario import (
    SIM_PRESS_GAP_S,
    SIM_PRESS_WINDOW_S,
    SIM_REMOTE,
    simulated_rssi,
)

RIG_FAULTS = frozenset({"ce_wrong", "gdo0_on_gpio23"})
ALL_FAULTS = SPI_FAULTS | GPIO_FAULTS | RIG_FAULTS
YES_PROMPTS = frozenset({"confirm_tx", "adjust_confirm"})
SAFETY_PROMPTS = YES_PROMPTS | {"effect", "off_confirm", "adjust_beep", "adjust_effect"}
PROMPT_ERRORS = (OSError, ValueError, termios.error) if os.name == "posix" else (OSError, ValueError)


class Rig:
    """Base: one cached SPI transport and one GPIO request at a time; close() releases both."""

    is_sim = False

    def __init__(self, config: Config) -> None:
        self.cfg = config
        self.clock: Callable[[], float] = time.monotonic
        self.sleep: Callable[[float], None] = time.sleep
        self.gpio_error: str = ""
        self._spi: SpiTransport | None = None
        self._spi_cs: int | None = None
        self._gpio: GpioInputs | None = None

    def _open_spi(self, cs: int, hz: int) -> SpiTransport:
        raise NotImplementedError

    def _open_gpio(self, lines: Sequence[int]) -> GpioInputs:
        raise NotImplementedError

    @property
    def interactive_input(self) -> bool:
        """Return whether stdin is an interactive terminal."""
        try:
            return sys.stdin is not None and sys.stdin.isatty()
        except (OSError, ValueError):
            return False

    def radio(self, cs: int | None = None, hz: int | None = None) -> CC1101:
        """A driver on chip-select ``cs`` at ``hz``; reuses the open transport when the chip-select matches."""
        cs = self.cfg.wiring.cs if cs is None else cs
        hz = hz or self.cfg.wiring.spi_hz
        if self._spi is None or self._spi_cs != cs:
            self._close_spi()
            self._spi, self._spi_cs = self._open_spi(cs, hz), cs
        self._spi.speed_hz = hz
        return CC1101(self._spi, timing=self.cfg.timing, clock=self.clock, sleep=self.sleep)

    def proflame(self, **parameters: Any) -> ProflameRadio:
        """Create the fireplace adapter on the session's shared chip transport."""
        return ProflameRadio(self.radio, self.cfg, **parameters)

    def open_gpio(self, lines: Sequence[int]) -> GpioInputs | None:
        """Request ``lines`` as inputs (releasing any previous request); None if GPIO is unavailable."""
        self._close_gpio()
        try:
            self._gpio = self._open_gpio(lines)
        except TransportError as exc:
            self.gpio_error = f"{exc} ({exc.hint})" if exc.hint else str(exc)
        return self._gpio

    def prompt(
        self,
        key: str,
        text: str,
        timeout_s: float | None = None,
        *,
        checkpoint: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> str:
        """Ask the operator within a relative timeout or an existing monotonic deadline."""
        raise NotImplementedError

    def announce(self, key: str, text: str) -> bool:
        """Display an operator instruction without waiting for terminal input."""
        raise NotImplementedError

    def _close_spi(self) -> None:
        spi = self._spi
        self._spi, self._spi_cs = None, None
        if spi is not None:
            spi.close()

    def _close_gpio(self) -> None:
        gpio, self._gpio = self._gpio, None
        if gpio is not None:
            gpio.close()

    def close(self) -> None:
        """Release the SPI transport and GPIO lines."""
        try:
            self._close_spi()
        finally:
            self._close_gpio()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()


class HardwareRig(Rig):
    """spidev + libgpiod on the Pi; prompts on the terminal."""

    def __init__(self, config: Config, *, lock_path: Path | None = None) -> None:
        super().__init__(config)
        self._radio_lock = RadioLock(lock_path)

    def __enter__(self) -> Self:
        self._radio_lock.acquire()
        return super().__enter__()

    def _open_spi(self, cs: int, hz: int) -> SpiTransport:
        self._radio_lock.acquire()
        return SpidevTransport(self.cfg.wiring.bus, cs, hz)

    def _open_gpio(self, lines: Sequence[int]) -> GpioInputs:
        self._radio_lock.acquire()
        return GpiodInputs(lines, self.cfg.wiring.gpiochip)

    def close(self) -> None:
        """Release both hardware handles before relinquishing the radio lock."""
        try:
            super().close()
        finally:
            self._radio_lock.close()

    def prompt(
        self,
        key: str,
        text: str,
        timeout_s: float | None = None,
        *,
        checkpoint: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> str:
        """Ask the operator, treating closed terminals and timeouts as no answer."""
        safety_prompt = key in SAFETY_PROMPTS
        try:
            if deadline is None and timeout_s is not None:
                deadline = self.clock() + timeout_s
            if deadline is not None and self.clock() >= deadline:
                return ""
            if safety_prompt:
                if os.name != "posix" or not self.interactive_input:
                    return ""
                if not self._show_prompt(text):
                    return ""
                termios.tcflush(sys.stdin, termios.TCIFLUSH)
            elif deadline is None and checkpoint is None:
                print(text, end="", flush=True)
                if os.name != "posix":
                    return sys.stdin.readline().strip()
            elif not self._show_prompt(text):
                return ""
            answer = self._read_answer(deadline, checkpoint, terminal_line=safety_prompt)
            if not answer and deadline is not None:
                self._show_prompt("(no answer)\n")
            return answer if key in YES_PROMPTS else answer.strip()
        except PROMPT_ERRORS:
            return ""

    def announce(self, key: str, text: str) -> bool:
        """Display the instruction and report whether the full text reached the terminal."""
        try:
            return self._show_prompt(text)
        except PROMPT_ERRORS:
            return False

    def _show_prompt(self, text: str) -> bool:
        # A backed-up terminal must not delay OFF or accept an answer to an unseen prompt.
        fd = sys.stdout.fileno()
        data = text.encode(sys.stdout.encoding or "utf-8", errors="replace")
        blocking = os.get_blocking(fd)
        try:
            os.set_blocking(fd, False)
            return os.write(fd, data) == len(data)
        finally:
            os.set_blocking(fd, blocking)

    def _read_answer(
        self, deadline: float | None, checkpoint: Callable[[], None] | None, *, terminal_line: bool
    ) -> str:
        # Read from the terminal directly so no Python input buffer can retain flushed data.
        # Take a canonical safety response in one read so a flush cannot splice two lines.
        fd = sys.stdin.fileno()
        answer = bytearray()
        read_size = 4096 if terminal_line else 1
        blocking = os.get_blocking(fd)
        try:
            os.set_blocking(fd, False)
            while True:
                if checkpoint is not None:
                    checkpoint()
                remaining = None if deadline is None else deadline - self.clock()
                if remaining is not None and remaining <= 0:
                    return ""
                timeout = remaining
                if checkpoint is not None:
                    timeout = OPERATOR_POLL_S if remaining is None else min(remaining, OPERATOR_POLL_S)
                ready, _, _ = select.select([fd], [], [], timeout)
                if not ready:
                    continue
                try:
                    data = os.read(fd, read_size)
                except BlockingIOError:
                    # ISIG can flush the line after select reports it ready.
                    answer.clear()
                    continue
                if not data:
                    return ""
                if terminal_line or data == b"\n":
                    line, newline, extra = data.partition(b"\n")
                    if not newline or extra:
                        return ""
                    if deadline is not None and self.clock() >= deadline:
                        return ""
                    answer.extend(line)
                    return answer.decode(sys.stdin.encoding or "utf-8", errors="replace")
                answer.extend(data)
        finally:
            os.set_blocking(fd, blocking)


class _Absent:
    """Nothing driving MISO on this chip-select: the Pi reads its pull-down."""

    speed_hz = 0

    def xfer(self, data: Sequence[int]) -> list[int]:
        return [UNDRIVEN_MISO_PI] * len(data)

    def close(self) -> None:
        pass


class SimRig(Rig):
    """Simulated chip, wiring, remote, and operator."""

    is_sim = True

    def __init__(
        self, config: Config, faults: set[str] | None = None, *, answers: dict[str, str] | None = None
    ) -> None:
        super().__init__(config)
        faults = set(faults or ())
        unknown = faults - ALL_FAULTS
        if unknown:
            raise ValueError(f"unknown simulated faults {sorted(unknown)}; known: {sorted(ALL_FAULTS)}")
        self.faults = faults
        self.chip = SimulatedCC1101(faults=faults & (SPI_FAULTS | GPIO_FAULTS), rssi_fn=self._rssi)
        self.clock = self.chip.clock
        self.sleep = self.chip.clock.sleep
        self.chip_cs = 1 if "ce_wrong" in faults else 0
        wiring = {23 if "gdo0_on_gpio23" in faults else config.wiring.gdo0_line: 0, config.wiring.gdo2_line: 2}
        self.gpio = SimGpio(self.chip, wiring)
        self.answers = {"confirm_tx": "YES", "adjust_confirm": "YES", "off_confirm": "OFF", **(answers or {})}
        self.remote_state = FireplaceState(power=False, flame=3, light=2, fan=1)
        self.prompts: list[str] = []

    def _rssi(self, timestamp: float, freq_hz: float) -> float:
        return simulated_rssi(freq_hz, self.chip.channel_bandwidth_hz, active=self.chip.air_active(timestamp))

    def _open_spi(self, cs: int, hz: int) -> SpiTransport:
        if cs != self.chip_cs:
            return _Absent()
        return self.chip

    def _open_gpio(self, lines: Sequence[int]) -> GpioInputs:
        return self.gpio

    # --- simulated operator and remote ---------------------------------------------------------
    def _press_cycle(self) -> list[FireplaceState]:
        """Light and fan presses: both command bytes change, the fire stays off (as the learn stage instructs)."""
        state = self.remote_state
        return [
            replace(state, light=4),
            replace(state, light=4, fan=2),
            replace(state, light=3, fan=2),
            replace(state, light=3),
        ]

    def _schedule_presses(self) -> None:
        silence = [0] * int(CHIP_RATE_BPS * SIM_PRESS_GAP_S)
        chips: list[int] = list(silence)
        cycle = self._press_cycle()
        burst_s = len(burst_chips(Frame.encode(cycle[0], SIM_REMOTE))) / CHIP_RATE_BPS
        presses = int(SIM_PRESS_WINDOW_S / (burst_s + SIM_PRESS_GAP_S))
        for i in range(presses):
            chips += burst_chips(Frame.encode(cycle[i % len(cycle)], SIM_REMOTE)) + silence
        self.remote_state = cycle[(presses - 1) % len(cycle)]
        self._schedule_air(chips)

    def _schedule_air(self, chips: Sequence[int]) -> None:
        oversample = self.cfg.radio.rx_oversample
        self.chip.on_air_rx.clear()
        self.chip.schedule_rx(chips_to_bytes([chip for chip in chips for _ in range(oversample)]))

    def announce(self, key: str, text: str) -> bool:
        """Simulate one light change under an already-burning baseline."""
        self.prompts.append(key)
        if key == "adjust_baseline":
            light = self.remote_state.light
            self.remote_state = replace(self.remote_state, power=True, light=light + (1 if light < LEVEL_MAX else -1))
            silence = [0] * int(CHIP_RATE_BPS * SIM_PRESS_GAP_S)
            self._schedule_air(silence + burst_chips(Frame.encode(self.remote_state, SIM_REMOTE)))
        return True

    def _last_tx_valid(self) -> bool:
        frames = find_frames(samples_to_chips(bytes_to_bits(bytes(self.chip.transmitted)), 1))
        return bool(frames) and all(frame.frame.ecc_matches(SIM_REMOTE) for frame in frames)

    def prompt(
        self,
        key: str,
        text: str,
        timeout_s: float | None = None,
        *,
        checkpoint: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> str:
        """Answer prompts using the simulated operator."""
        if checkpoint is not None:
            checkpoint()
        if deadline is not None and self.clock() >= deadline:
            return ""
        self.prompts.append(key)
        if key == "press_buttons":
            self._schedule_presses()
            return ""
        if key in ("beep", "effect"):
            answer = self.answers.get(key) or ("y" if self._last_tx_valid() else "n")
            self.chip.transmitted.clear()
            return answer
        if key in ("adjust_beep", "adjust_effect"):
            return self.answers.get(key, "y" if self._last_tx_valid() else "n")
        return self.answers.get(key, "")

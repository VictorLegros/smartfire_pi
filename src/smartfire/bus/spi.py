# SPDX-License-Identifier: GPL-3.0-or-later
"""SPI and GPIO transports. Hardware modules are imported lazily, so this file imports on any machine."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from typing import Any, Protocol


class TransportError(RuntimeError):
    """The SPI or GPIO device could not be opened or used. ``hint`` names the likely fix."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


class SpiTransport(Protocol):
    """Full-duplex SPI: send bytes, return the bytes clocked in at the same time."""

    speed_hz: int

    def xfer(self, data: Sequence[int]) -> list[int]:
        """Exchange one sequence of bytes over the SPI bus."""
        ...

    def close(self) -> None:
        """Release any held transport or GPIO resources."""
        ...


def import_driver(module: str, package: str) -> Any:
    """Load a Pi-only binding and diagnose a missing system package."""
    if module not in {"spidev", "gpiod"}:
        raise ValueError(f"unknown hardware driver: {module}")
    # Lazy: these modules exist only on the Pi (apt), and the rest of the package must import anywhere.
    try:
        return __import__(module)
    except ImportError as exc:
        raise TransportError(f"{module} module not available", f"sudo apt install {package}") from exc


class SpidevTransport:
    """Linux ``/dev/spidevB.C`` via the ``spidev`` module (apt: python3-spidev)."""

    def __init__(self, bus: int = 0, device: int = 0, speed_hz: int = 500_000) -> None:
        spidev = import_driver("spidev", "python3-spidev")
        self._spi = spidev.SpiDev()
        try:
            self._spi.open(bus, device)
        except FileNotFoundError as exc:
            raise TransportError(
                f"/dev/spidev{bus}.{device} not found",
                "enable SPI (dtparam=spi=on in config.txt, or raspi-config) and reboot",
            ) from exc
        except PermissionError as exc:
            raise TransportError(
                f"no permission for /dev/spidev{bus}.{device}", "add the user to the 'spi' group and log in again"
            ) from exc
        except OSError as exc:
            raise TransportError(f"cannot open /dev/spidev{bus}.{device}: {exc}") from exc
        try:
            self._spi.mode = 0
            self.speed_hz = speed_hz
        except (OSError, ValueError, TypeError, TransportError) as exc:
            with suppress(OSError):
                self._spi.close()
            raise TransportError(f"cannot configure /dev/spidev{bus}.{device}: {exc}") from exc
        self.bus, self.device = bus, device

    @property
    def speed_hz(self) -> int:
        """Return the configured SPI bus clock in Hz."""
        return int(self._spi.max_speed_hz)

    @speed_hz.setter
    def speed_hz(self, value: int) -> None:
        try:
            self._spi.max_speed_hz = int(value)
        except OSError as exc:
            raise TransportError(f"cannot set SPI clock to {value} Hz: {exc}") from exc

    def xfer(self, data: Sequence[int]) -> list[int]:
        """Exchange one sequence of bytes over the SPI bus."""
        return list(self._spi.xfer2(list(data)))

    def close(self) -> None:
        """Release any held transport or GPIO resources."""
        self._spi.close()

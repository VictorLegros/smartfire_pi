# SPDX-License-Identifier: GPL-3.0-or-later
"""SPI and GPIO transports. Hardware modules are imported lazily, so this file imports on any machine."""

from __future__ import annotations

import errno
from collections.abc import Sequence
from contextlib import ExitStack, suppress
from typing import Any, Protocol

from .spi import TransportError, import_driver


class GpioInputs(Protocol):
    """Read-only access to GPIO input lines, by BCM line number."""

    def read(self, line: int) -> int:
        """Read the requested BCM GPIO input line."""
        ...

    def close(self) -> None:
        """Release any held transport or GPIO resources."""
        ...


class GpiodInputs:
    """GPIO inputs via libgpiod Python bindings; supports both the v2 and the v1 API."""

    def __init__(self, lines: Sequence[int], chip: str = "/dev/gpiochip0", consumer: str = "smartfire") -> None:
        gpiod = import_driver("gpiod", "python3-libgpiod")
        self._lines = tuple(lines)
        self._v2 = hasattr(gpiod, "request_lines")
        self._req: Any = None
        self._chip: Any = None
        self._held: dict[int, Any] = {}
        try:
            if self._v2:
                from gpiod.line import Direction  # type: ignore[import-not-found]  # lazy, as above

                settings = gpiod.LineSettings(direction=Direction.INPUT)
                self._req = gpiod.request_lines(chip, consumer=consumer, config=dict.fromkeys(self._lines, settings))
            else:
                self._chip = gpiod.Chip(chip.removeprefix("/dev/"))
                for line in self._lines:
                    handle = self._chip.get_line(line)
                    handle.request(consumer=consumer, type=gpiod.LINE_REQ_DIR_IN)
                    self._held[line] = handle
        except BaseException as exc:
            with suppress(OSError):
                self.close()
            if not isinstance(exc, OSError):
                raise
            if isinstance(exc, PermissionError):
                raise TransportError(f"no permission for {chip}", "add the user to the 'gpio' group") from exc
            hint = "another process holds a line; check with `gpioinfo`" if exc.errno == errno.EBUSY else ""
            raise TransportError(f"cannot request GPIO lines {self._lines} on {chip}: {exc}", hint) from exc

    def read(self, line: int) -> int:
        """Read the requested BCM GPIO input line."""
        try:
            if self._v2:
                return 1 if self._req.get_value(line).value else 0
            return int(self._held[line].get_value())
        except OSError as exc:
            raise TransportError(f"cannot read GPIO{line}: {exc}", "check the GPIO request and wiring") from exc

    def close(self) -> None:
        """Release any held transport or GPIO resources."""
        with ExitStack() as cleanup:
            if self._chip is not None:
                cleanup.callback(self._chip.close)
                self._chip = None
            for handle in self._held.values():
                cleanup.callback(handle.release)
            self._held.clear()
            if self._req is not None:
                cleanup.callback(self._req.release)
                self._req = None

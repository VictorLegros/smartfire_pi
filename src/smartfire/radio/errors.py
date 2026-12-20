# SPDX-License-Identifier: GPL-3.0-or-later
"""Translate chip and transport failures into actionable radio diagnostics."""

from collections.abc import Iterator
from contextlib import contextmanager

from ..bus.spi import TransportError
from ..cc1101.driver import CC1101Error


class FireplaceError(RuntimeError):
    """The fireplace radio could not be opened or used."""


class RadioInUseError(FireplaceError):
    """Another local session already owns the radio."""


class RadioError(FireplaceError):
    """A diagnosed radio failure suitable for stage or command reports."""

    def __init__(self, message: str, *, check: str = "radio", hint: str = "", recent_status_bytes: str = "") -> None:
        super().__init__(message)
        self.check = check
        self.hint = hint
        self.recent_status_bytes = recent_status_bytes


@contextmanager
def diagnose_chip_errors() -> Iterator[None]:
    """Convert expected failures without exposing chip types to the harness."""
    try:
        yield
    except TransportError as exc:
        raise RadioError(str(exc), check="transport", hint=exc.hint) from exc
    except CC1101Error as exc:
        recent = " ".join(f"{entry.op}:{entry.status.raw:02X}" for entry in exc.trace[-6:])
        raise RadioError(
            f"{type(exc).__name__}: {exc}",
            hint="run `smartfire ladder` to localise the fault (spi, gdo, configure)",
            recent_status_bytes=recent,
        ) from exc

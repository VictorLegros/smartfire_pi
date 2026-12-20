# SPDX-License-Identifier: GPL-3.0-or-later
"""Record session signals so the procedure can abort at a safe point."""

from __future__ import annotations

import signal
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from types import FrameType


class OperatorAbortError(BaseException):
    """An operator or session interruption was detected at a safe point."""


@dataclass
class OperatorSignals:
    """The first received signal for the final report."""

    first: int | None = None

    @property
    def first_signal(self) -> str | None:
        """Name the first signal received during the procedure."""
        return None if self.first is None else signal.Signals(self.first).name

    def receive(self, signum: int, _frame: FrameType | None) -> None:
        """Store the signal without raising inside a transition, send, or cleanup step."""
        if self.first is None:
            self.first = signum

    def raise_if_received(self) -> None:
        """Abort an ON operation at a checkpoint."""
        if self.first is not None:
            raise OperatorAbortError(signal.Signals(self.first).name)


@contextmanager
def collect_operator_signals() -> Iterator[OperatorSignals]:
    """Keep cancellation cooperative, including signals delivered through another thread."""
    if threading.current_thread() is not threading.main_thread():
        raise ValueError("the command stage must run on the main thread so operator signals can be handled")
    received = OperatorSignals()
    previous = {}
    try:
        for name in ("SIGINT", "SIGHUP", "SIGTERM", "SIGTSTP", "SIGQUIT", "SIGTTIN", "SIGTTOU"):
            if hasattr(signal, name):
                signum = getattr(signal, name)
                handler = signal.SIG_IGN if name in {"SIGTTIN", "SIGTTOU"} else received.receive
                previous[signum] = signal.signal(signum, handler)
        yield received
    finally:
        for signum, original in previous.items():
            signal.signal(signum, original)

# SPDX-License-Identifier: GPL-3.0-or-later
"""Schedule connectivity samples without blocking the safety loop."""

from __future__ import annotations

import socket
from collections.abc import Callable
from enum import Enum
from queue import Empty, SimpleQueue
from threading import Thread
from typing import cast

from .config import Connectivity

Probe = Callable[[Connectivity], bool]


class Reachability(Enum):
    """Represent the public reachability value for the most recent probe round."""

    UNKNOWN = None
    ONLINE = True
    OFFLINE = False


def tcp_probe(config: Connectivity) -> bool:
    """Return whether any configured probe address accepts a connection."""
    for address in config.hosts:
        try:
            with socket.create_connection(address, timeout=config.probe_timeout_s):
                return True
        except OSError:
            continue
    return False


def _launch(target: Callable[[], None]) -> None:
    Thread(target=target, name="smartfire-connectivity", daemon=True).start()


class ProbeMonitor:
    """Track reachability and the start time of the current outage."""

    def __init__(
        self,
        config: Connectivity,
        clock: Callable[[], float],
        probe: Probe,
        launch: Callable[[Callable[[], None]], None] = _launch,
    ) -> None:
        self.config = config
        self.clock = clock
        self.probe = probe
        self.launch = launch
        self._reachability = Reachability.UNKNOWN
        self.first_down_at: float | None = None
        self.next_probe = 0.0
        self.active: tuple[float, SimpleQueue[tuple[float, bool]]] | None = None

    @property
    def online(self) -> bool | None:
        """Return reachability, or None before the first completed round."""
        return cast(bool | None, self._reachability.value)

    def _sample(self, results: SimpleQueue[tuple[float, bool]]) -> None:
        try:
            online = self.probe(self.config)
        except Exception:
            # A failing probe has the same observable meaning as a failed TCP connection.
            online = False
        results.put((self.clock(), online))

    def _record(self, at: float, *, online: bool) -> None:
        self._reachability = Reachability.ONLINE if online else Reachability.OFFLINE
        if online:
            self.first_down_at = None
        elif self.first_down_at is None:
            self.first_down_at = at

    def tick(self, now: float) -> None:
        """Collect a finished sample and launch a probe when one is due."""
        if not self.config.enabled:
            return
        self._collect(now)
        if self.active is None and now >= self.next_probe:
            self.next_probe = now + self.config.probe_interval_s
            deadline = now + self.config.probe_timeout_s * len(self.config.hosts)
            results: SimpleQueue[tuple[float, bool]] = SimpleQueue()
            self.active = (deadline, results)
            # A late worker can only publish into its own round's queue.
            self.launch(lambda: self._sample(results))
            self._collect(now)

    def _collect(self, now: float) -> None:
        if self.active is None:
            return
        deadline, results = self.active
        try:
            sampled_at, online = results.get_nowait()
        except Empty:
            if now < deadline:
                return
            sampled_at, online = deadline, False
        self._record(min(sampled_at, deadline), online=online and sampled_at <= deadline)
        self.active = None

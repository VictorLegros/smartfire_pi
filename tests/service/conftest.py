# SPDX-License-Identifier: GPL-3.0-or-later
"""Off-hardware test support for the command service."""

import sys
from collections import deque
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from smartfire import Features, SelfTest, SendResult
from smartfire_service.daemon.config import Settings
from smartfire_service.daemon.probe import ProbeMonitor
from smartfire_service.daemon.supervisor import Supervisor


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class SimRadio:
    def __init__(self, clock):
        self.clock = clock
        self.outcomes = deque()
        self.sends = []
        self.opened = 0
        self.closed = 0
        self.healthy = True
        self.available = True
        self.before_send = None

    @contextmanager
    def session(self):
        self.opened += 1
        if not self.available:
            raise OSError("test radio unavailable")
        try:
            yield self
        finally:
            self.closed += 1

    def self_test(self):
        return SelfTest(self.healthy, "synthetic readback")

    def send(self, state):
        self.sends.append((self.clock(), state))
        if self.before_send is not None:
            self.before_send(state)
        success = self.outcomes.popleft() if self.outcomes else True
        # The service must not publish this driver's internal detail.
        return SendResult(success, 0.2 if success else 0, "private synthetic radio detail")


@pytest.fixture
def short_socket():
    # macOS's default per-user temporary directory exceeds the Unix socket path limit.
    with TemporaryDirectory(prefix="sfp-", dir="/tmp" if sys.platform == "darwin" else None) as directory:
        yield Path(directory) / "s"


@pytest.fixture
def harness(tmp_path, short_socket):
    clock = Clock()
    radio = SimRadio(clock)
    online = [True]
    paths = replace(Settings().paths, state_dir=tmp_path, socket=short_socket)

    def build(*, config=None, features=None):
        settings = replace(config or Settings(), paths=paths)
        probe = ProbeMonitor(settings.connectivity, clock, lambda _: online[0], launch=lambda target: target())
        return Supervisor(
            settings,
            features or Features(),
            radio.session,
            probe,
            clock=clock,
            sleep=clock.advance,
        )

    return clock, radio, online, build

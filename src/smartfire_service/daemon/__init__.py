# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the local radio daemon and translate startup and runtime errors to exit codes."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from types import FrameType

from smartfire import Fireplace, FireplaceError, LearnedRecord, load_record

from .config import CONFIG_PATH, Connectivity, Paths, load_configuration
from .probe import ProbeMonitor, tcp_probe
from .server import command_socket, serve
from .storage import exclusive_file
from .supervisor import Supervisor

LOG = logging.getLogger(__name__)
TICK_INTERVAL_S = 1.0
STATE_DIRECTORY_MODE = 0o750
DAEMON_LOCK_NAME = ".radiod.lock"
NOTIFY_READY = "READY=1"
NOTIFY_WATCHDOG = "WATCHDOG=1"


def simulation_record() -> LearnedRecord:
    """Return a synthetic profile for off-hardware daemon runs."""
    return LearnedRecord.from_json(
        {
            "profile": {"variant": "legacy-7-word", "serial": "A1B2C3", "c1": "3", "d1": "5", "c2": "9", "d2": "C"},
            "last_state": {},
            "last_state_source": "observed",
            "frequency_hz": 315_060_000,
            "copies": 5,
            "gap_chips": 22,
            "updated_at": 0,
        }
    )


def _simulated_probe(config: Connectivity) -> bool:
    return True


def notify(message: str) -> None:
    """Send a status datagram when systemd has supplied a notify socket."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.setblocking(False)
            client.sendto(message.encode("ascii"), address)
    except OSError:
        LOG.warning("systemd notification failed")


@contextmanager
def termination_signals(supervisor: Supervisor) -> Iterator[None]:
    """Mark the supervisor as stopping on SIGTERM or SIGINT."""

    def request_stop(signum: int, frame: FrameType | None) -> None:
        supervisor.stopping = True

    signals = (signal.SIGTERM, signal.SIGINT)
    previous = {signum: signal.signal(signum, request_stop) for signum in signals}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _run(supervisor: Supervisor, paths: Paths, *, simulate: bool) -> None:
    paths.state_dir.mkdir(mode=STATE_DIRECTORY_MODE, parents=True, exist_ok=True)
    with termination_signals(supervisor), exclusive_file(paths.state_dir / DAEMON_LOCK_NAME):
        try:
            supervisor.start()
            with command_socket(paths.socket, supervisor, simulate=simulate) as server, serve(server):
                notify(NOTIFY_READY)
                while not supervisor.stopping:
                    started = supervisor.clock()
                    supervisor.tick()
                    notify(NOTIFY_WATCHDOG)
                    remaining = TICK_INTERVAL_S - (supervisor.clock() - started)
                    if remaining > 0 and not supervisor.stopping:
                        time.sleep(remaining)
        finally:
            supervisor.stop()


def main(argv: Sequence[str] | None = None) -> int:
    """Parse daemon options and run the local service."""
    parser = argparse.ArgumentParser(prog="smartfire-radiod", description="Serve the local fireplace command socket.")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--simulate", action="store_true")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--socket", type=Path)
    args = parser.parse_args(argv)
    if args.simulate and (args.state_dir is None or args.socket is None):
        parser.error("--simulate requires a separate --state-dir and --socket")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        settings, config = load_configuration(args.config, simulate=args.simulate)
        paths = replace(
            settings.paths,
            state_dir=args.state_dir or settings.paths.state_dir,
            socket=args.socket or settings.paths.socket,
        )
        if args.simulate and (
            paths.state_dir.resolve() in {Paths.state_dir, settings.paths.state_dir.resolve()}
            or paths.socket.resolve() in {Paths.socket, settings.paths.socket.resolve()}
        ):
            parser.error("simulation paths must be separate from the configured service")
        settings = replace(settings, paths=paths)

        # The simulator must never open local hardware or make outbound connectivity probes.
        def radio() -> AbstractContextManager[Fireplace]:
            record = simulation_record() if args.simulate else load_record(paths.profile)
            return Fireplace.open(config, record, simulate=args.simulate)

        clock = time.monotonic
        network = ProbeMonitor(settings.connectivity, clock, _simulated_probe if args.simulate else tcp_probe)
        supervisor = Supervisor(settings, config.features, radio, network, clock=clock)
        _run(supervisor, paths, simulate=args.simulate)
    except (OSError, ValueError, KeyError, TypeError, FireplaceError):
        LOG.error("daemon startup or runtime failed, check local configuration and filesystem permissions")
        return 1
    return 0

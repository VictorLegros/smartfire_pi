# SPDX-License-Identifier: GPL-3.0-or-later
"""Local web entry point."""

from __future__ import annotations

import argparse
import logging
import signal
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

from .config import CONFIG_PATH, DEFAULT_BIND, Settings, load_settings
from .server import WebServer

LOG = logging.getLogger(__name__)


def _serve(bind: str, settings: Settings, dev_identity: str | None) -> None:
    stopping = False

    def request_stop(signum: int, frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True

    signals = (signal.SIGTERM, signal.SIGINT)
    previous = {signum: signal.signal(signum, request_stop) for signum in signals}
    try:
        with WebServer(bind, settings, dev_identity=dev_identity) as server:
            if settings.unix_socket is None:
                LOG.info("Serving SmartFire on %s port %d", server.server_name, server.server_port)
            else:
                LOG.info("Serving SmartFire on Unix socket %s", settings.unix_socket)
            server.timeout = 0.5
            while not stopping:
                server.handle_request()
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the local HTTP service and return its exit code."""
    parser = argparse.ArgumentParser(prog="smartfire-web", description="Serve the fireplace UI over a local socket.")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--bind", default=DEFAULT_BIND, help="TCP loopback address, default 127.0.0.1")
    parser.add_argument("--dev-identity", help="trust this login for loopback TCP requests during development")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = load_settings(args.config)
        _serve(args.bind, settings, args.dev_identity)
    except (OSError, ValueError) as exc:
        LOG.error("Web startup or runtime failed: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0

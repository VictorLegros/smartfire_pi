# SPDX-License-Identifier: GPL-3.0-or-later
"""Call the versioned Unix command socket.

Exchange raises OSError for transport failures and ValueError or RecursionError
for malformed responses. The CLI reports these with exit code 2.
"""

from __future__ import annotations

import argparse
import getpass
import json
import socket
import sys
from collections.abc import Sequence
from typing import Any

from .protocol import (
    CHECK_IN,
    DEFAULT_SOCKET,
    GET_STATE,
    LINE_END_BYTES,
    OFF,
    STEP,
    STEP_DIRECTIONS,
    STEP_FIELDS,
    TURN_ON,
    VERSION,
    Request,
)

# Two maximum OFF batches take up to 26 s of burst airtime and spacing.
CLIENT_TIMEOUT_S = 35.0
RESPONSE_LIMIT = 32768


def exchange(path: str, request: Request) -> dict[str, Any]:
    """Exchange one request and validate the daemon's reply."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(CLIENT_TIMEOUT_S)
        connection.connect(path)
        connection.sendall(request.encode())
        with connection.makefile("rb") as stream:
            line = stream.readline(RESPONSE_LIMIT + 1)
    if len(line) > RESPONSE_LIMIT or not line.endswith(LINE_END_BYTES):
        raise ValueError("invalid response line")
    result = json.loads(line)
    if (
        not isinstance(result, dict)
        or type(result.get("v")) is not int
        or result["v"] != VERSION
        or type(result.get("ok")) is not bool
        or not isinstance(result.get("status"), dict)
        or (result["ok"] and result.get("error") is not None)
        or (not result["ok"] and not isinstance(result.get("error"), dict))
    ):
        raise ValueError("invalid response schema")
    return result


def _print_status(status: dict[str, Any]) -> None:
    state = status.get("state")
    if isinstance(state, dict):
        power = "ON" if state.get("power") else "OFF"
        levels = " ".join(
            f"{field}={state[field]}" for field in ("flame", "light", "fan", "front", "aux") if field in state
        )
        print(f"{power} {levels} (commanded)")
    else:
        print("State unknown")
    if status.get("fault"):
        print(f"Fault {status['fault']}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="smartfire-ctl", description="Use the local fireplace command socket.")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--json", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("state")
    commands.add_parser("on")
    commands.add_parser(OFF)
    step = commands.add_parser(STEP)
    step.add_argument("field", choices=STEP_FIELDS)
    step.add_argument("direction", choices=tuple(STEP_DIRECTIONS))
    commands.add_parser("check-in")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the local command client and return its exit code."""
    args = _parser().parse_args(argv)
    try:
        actor = f"local:{getpass.getuser()}"
        if args.command == "on":
            request = Request(TURN_ON, actor)
        elif args.command == STEP:
            request = Request(STEP, actor, args.field, STEP_DIRECTIONS[args.direction])
        elif args.command == OFF:
            request = Request(OFF, actor)
        elif args.command == "check-in":
            request = Request(CHECK_IN, actor)
        else:
            request = Request(GET_STATE, actor)
        result = exchange(args.socket, request)
    except (OSError, ValueError, RecursionError):
        print("Could not complete the request over the command socket", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        _print_status(result["status"])
    else:
        print(result["error"].get("code", "refused"), file=sys.stderr)
    return 0 if result["ok"] else 1

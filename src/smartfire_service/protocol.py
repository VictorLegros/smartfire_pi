# SPDX-License-Identifier: GPL-3.0-or-later
"""Define the versioned command schema.

Invalid requests raise BadRequest. The socket handler and HTTP adapter turn
that error into their own client responses.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final, Literal, cast, get_args

VERSION = 1
LINE_LIMIT = 4096
ACTOR_LIMIT = 128
DEFAULT_SOCKET = "/run/smartfire/command.sock"
GET_STATE: Final = "get_state"
TURN_ON: Final = "turn_on"
STEP: Final = "step"
OFF: Final = "off"
CHECK_IN: Final = "check_in"
Op = Literal["get_state", "turn_on", "step", "off", "check_in"]
OPS = (GET_STATE, TURN_ON, STEP, OFF, CHECK_IN)
StepField = Literal["flame", "light", "fan"]
STEP_FIELDS: tuple[StepField, ...] = get_args(StepField)
STEP_DIRECTIONS = {"up": 1, "down": -1}
BAD_REQUEST = "bad_request"
FORBIDDEN = "forbidden"
LINE_END = "\n"
LINE_END_BYTES = LINE_END.encode("ascii")


class BadRequest(ValueError):
    """A message does not match the command protocol."""


@dataclass(frozen=True)
class Request:
    """Represent one command and its claimed actor."""

    op: Op
    actor: str
    field: StepField | None = None
    delta: int = 0

    @property
    def args(self) -> dict[str, str | int]:
        """Build the operation-specific fields for the wire request."""
        return {} if self.field is None else {"field": self.field, "delta": self.delta}

    def encode(self) -> bytes:
        """Encode this command as one newline-delimited JSON message."""
        return encode_line({"v": VERSION, "op": self.op, "actor": self.actor, "args": self.args})


def encode_line(payload: dict[str, object]) -> bytes:
    """Encode compact ASCII JSON followed by a newline."""
    return (json.dumps(payload, separators=(",", ":"), allow_nan=False) + LINE_END).encode("ascii")


def json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Build a JSON object while rejecting duplicate keys."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BadRequest("duplicate JSON key")
        result[key] = value
    return result


def reject_constant(value: str) -> object:
    """Reject a non-finite numeric token from the JSON decoder."""
    raise BadRequest("invalid JSON constant")


def decode_json(data: bytes) -> object:
    """Decode UTF-8 JSON with the command protocol's duplicate-key and number rules."""
    return json.loads(data.decode("utf-8"), object_pairs_hook=json_object, parse_constant=reject_constant)


def parse_request(line: bytes) -> Request:
    """Decode one complete line or raise BadRequest for invalid input."""
    if len(line) > LINE_LIMIT or not line.endswith(LINE_END_BYTES):
        raise BadRequest(f"expected a JSON line of at most {LINE_LIMIT} bytes")
    try:
        value = decode_json(line)
    except (ValueError, RecursionError) as exc:
        raise BadRequest("invalid request JSON") from exc
    if not isinstance(value, dict) or set(value) - {"v", "op", "actor", "args"}:
        raise BadRequest("invalid request keys")
    version, op, actor, args = (value.get("v"), value.get("op"), value.get("actor"), value.get("args", {}))
    if type(version) is not int or version != VERSION:
        raise BadRequest("unsupported protocol version")
    if op not in OPS:
        raise BadRequest("unknown operation")
    if not isinstance(actor, str) or not 1 <= len(actor) <= ACTOR_LIMIT or not actor.isprintable():
        raise BadRequest(f"actor must have 1 to {ACTOR_LIMIT} printable characters")
    if not isinstance(args, dict):
        raise BadRequest("args must be an object")
    if op != STEP:
        if args:
            raise BadRequest("this operation takes no arguments")
        return Request(cast(Op, op), actor)
    return _step_request(actor, args)


def _step_request(actor: str, args: dict[str, object]) -> Request:
    if set(args) != {"field", "delta"}:
        raise BadRequest("step takes field and delta")
    field, delta = args["field"], args["delta"]
    if field not in STEP_FIELDS or type(delta) is not int or delta not in STEP_DIRECTIONS.values():
        raise BadRequest("step needs flame, light or fan, and delta -1 or 1")
    return Request(STEP, actor, field, delta)


def response(status: dict[str, object], code: str | None = None, message: str = "") -> dict[str, object]:
    """Build the versioned response envelope for success or refusal."""
    error = None if code is None else {"code": code, "message": message}
    return {"v": VERSION, "ok": error is None, "error": error, "status": status}

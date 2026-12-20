# SPDX-License-Identifier: GPL-3.0-or-later
"""Fetch a fresh JPEG from the configured loopback µStreamer."""

from __future__ import annotations

import io
import json
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from http.client import HTTPException, HTTPResponse
from math import isfinite

from .config import CameraAddress
from .http_io import APPLICATION_JSON, CONNECTION, HOST_HEADER, IMAGE_JPEG, DeadlineReader, remaining

UPSTREAM_TIMEOUT_S = 3.0
MAX_FRAME_AGE_S = 5.0
STATE_LIMIT = 16 * 1024
JPEG_LIMIT = 2 * 1024 * 1024
CAMERA_UNAVAILABLE = "Camera unavailable"
CAMERA_OFFLINE = "Camera offline"
SOURCE_ONLINE_HEADER = "x-ustreamer-online"
GRAB_BEGIN_HEADER = "x-ustreamer-grab-begin-timestamp"
GRAB_HEADER = "x-ustreamer-grab-timestamp"
SEND_TIMESTAMP_HEADER = "x-ustreamer-send-timestamp"
JPEG_START = b"\xff\xd8"
JPEG_END = b"\xff\xd9"


class CameraError(ValueError):
    """An upstream response cannot be presented as a live snapshot."""


@dataclass(frozen=True)
class Snapshot:
    """Carry a validated JPEG and its observed age at fetch time."""

    jpeg: bytes
    fetched_at: str
    age_s: float


def _fetch(
    address: CameraAddress, path: str, content_type: str, limit: int, deadline: float
) -> tuple[bytes, dict[str, str]]:
    host = f"[{address.host}]" if ":" in address.host else address.host
    request = f"GET {path} HTTP/1.1\r\n{HOST_HEADER}: {host}:{address.port}\r\n{CONNECTION}: close\r\n\r\n"
    with socket.create_connection((address.host, address.port), timeout=remaining(deadline)) as connection:
        connection.settimeout(remaining(deadline))
        connection.sendall(request.encode("ascii"))
        with HTTPResponse(connection, method="GET") as reply:
            # Keep the stdlib HTTP parser and bound its header and body reads.
            reply.fp.close()
            reply.fp = io.BufferedReader(DeadlineReader(connection, deadline))
            reply.begin()
            if reply.status != HTTPStatus.OK or reply.headers.get_content_type() != content_type:
                raise CameraError(CAMERA_UNAVAILABLE)
            if reply.length is not None and reply.length > limit:
                raise CameraError("Camera response too large")
            expected_length = reply.length
            data = reply.read(limit + 1)
            remaining(deadline)
            if len(data) > limit or (expected_length is not None and len(data) != expected_length):
                raise CameraError("Invalid camera response size")
            return data, {name.lower(): value for name, value in reply.getheaders()}


def fetch_snapshot(address: CameraAddress) -> Snapshot:
    """Fetch a fresh JPEG or raise CameraError when it cannot be verified."""
    deadline = time.monotonic() + UPSTREAM_TIMEOUT_S
    try:
        data, _ = _fetch(address, "/state", APPLICATION_JSON, STATE_LIMIT, deadline)
        state = json.loads(data)
        if state["ok"] is not True or state["result"]["source"]["online"] is not True:
            raise CameraError(CAMERA_OFFLINE)

        started = time.monotonic()
        jpeg, headers = _fetch(address, "/snapshot", IMAGE_JPEG, JPEG_LIMIT, deadline)
        if headers.get(SOURCE_ONLINE_HEADER) != "true":
            raise CameraError(CAMERA_OFFLINE)
        if not jpeg.startswith(JPEG_START) or not jpeg.endswith(JPEG_END):
            raise CameraError("Invalid camera image")

        # µStreamer 5.x and 6.x name the grab timestamp differently. Both use
        # the same monotonic clock for grab and send, so no clock sync is needed.
        grabbed = float(headers.get(GRAB_BEGIN_HEADER) or headers[GRAB_HEADER])
        sent = float(headers[SEND_TIMESTAMP_HEADER])
        age = sent - grabbed
        if not isfinite(age) or age < 0 or grabbed <= 0:
            raise CameraError("Camera frame age unknown")
        age += time.monotonic() - started
        if age >= MAX_FRAME_AGE_S:
            raise CameraError("Camera frame is stale")
    except CameraError:
        raise
    except (HTTPException, OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise CameraError(CAMERA_UNAVAILABLE) from exc
    return Snapshot(jpeg, datetime.now(UTC).isoformat(timespec="milliseconds"), age)

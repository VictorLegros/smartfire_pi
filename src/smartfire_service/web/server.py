# SPDX-License-Identifier: GPL-3.0-or-later
"""Authenticate HTTP requests and forward approved operations to the command socket.

HTTPError carries client errors to dispatch. Disconnects end a response or
stream, and listener startup errors propagate to the web entry point.
"""

from __future__ import annotations

import io
import logging
import os
import re
import socket
import time
from contextlib import ExitStack, suppress
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from threading import BoundedSemaphore, Event, Lock
from typing import Any, cast

from ..ctl import exchange
from ..protocol import (
    BAD_REQUEST,
    CHECK_IN,
    FORBIDDEN,
    GET_STATE,
    OFF,
    STEP,
    TURN_ON,
    VERSION,
    BadRequest,
    Request,
    decode_json,
    encode_line,
    parse_request,
)
from .camera import CameraError, fetch_snapshot
from .config import ACTOR_PREFIX, Settings, loopback, valid_login
from .http_io import APPLICATION_JSON, CONNECTION, CONTENT_LENGTH, CONTENT_TYPE, HOST_HEADER, IMAGE_JPEG, DeadlineReader
from .unix_socket import bind_unix_socket

LOG = logging.getLogger(__name__)
BODY_LIMIT = 1024
BODY_LENGTH_DIGITS = len(str(BODY_LIMIT))  # Bound int conversion before reading the body.
HTTP_TIMEOUT_S = 5.0
EVENT_POLL_S = 1.0
HEARTBEAT_S = 15.0
EVENT_SLOTS = 16
CAMERA_SLOTS = 2
DENIAL_LOG_INTERVAL_S = 60.0
DENIAL_LOG_LIMIT = 1024
LOGIN_HEADER = "Tailscale-User-Login"
FORWARDED_HOST_HEADER = "X-Forwarded-Host"
FORWARDED_PROTO_HEADER = "X-Forwarded-Proto"
ORIGIN_HEADER = "Origin"
COMMAND_HEADER = "X-Smartfire"
TRANSFER_ENCODING_HEADER = "Transfer-Encoding"
CAMERA_ONLINE_HEADER = "X-Camera-Online"
CAMERA_AGE_HEADER = "X-Camera-Age-S"
CAMERA_FETCHED_HEADER = "X-Camera-Fetched-At"
NOT_FOUND = "not_found"
STATIC_DIR = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/static/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/app.webmanifest": ("app.webmanifest", "application/manifest+json"),
    "/static/icon.svg": ("icon.svg", "image/svg+xml"),
}
COMMANDS = {f"/api/{op}": op for op in (TURN_ON, STEP, OFF, CHECK_IN)}
HOST = re.compile(r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?")
CSP = "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


class HTTPError(Exception):
    """Carry a client-facing HTTP status, code, and message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        self.message = message


class WebServer(ThreadingHTTPServer):
    """Serve authenticated requests with separate connection, event, and camera budgets."""

    request_queue_size = 32

    def __init__(self, bind: str, settings: Settings, *, dev_identity: str | None = None) -> None:
        address: str | tuple[str, int]
        if settings.unix_socket is None:
            host = loopback(bind)
            self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
            address = (host, settings.port)
            if dev_identity is not None and not valid_login(dev_identity):
                raise ValueError("invalid development login")
        else:
            if dev_identity is not None:
                raise ValueError("--dev-identity requires loopback TCP and cannot be used with unix_socket")
            if os.name != "posix":
                raise ValueError("unix_socket requires POSIX socket permissions")
            self.address_family = socket.AF_UNIX
            address = settings.unix_socket
        self.settings = settings
        self.dev_identity = dev_identity
        self._listener_cleanup = ExitStack()
        self.stopped = Event()
        self.connections = BoundedSemaphore(self.request_queue_size)
        # Long-lived streams and slow cameras get separate budgets from commands.
        self.event_slots = BoundedSemaphore(EVENT_SLOTS)
        self.camera_slots = BoundedSemaphore(CAMERA_SLOTS)
        self._denial_log: dict[str | None, float] = {}
        self._denial_lock = Lock()
        # The inherited TCPServer constructor also backs UnixStreamServer at runtime.
        super().__init__(address, WebHandler)  # type: ignore[arg-type]
        if dev_identity is not None:
            LOG.warning("DEVELOPMENT IDENTITY ENABLED: all loopback requests bypass Tailscale authentication")

    def log_denial(self, status: int, claim: str | None) -> None:
        """Log a claimed login at most once per denial window."""
        with self._denial_lock:
            now = time.monotonic()
            while self._denial_log:
                first = next(iter(self._denial_log))
                if now - self._denial_log[first] < DENIAL_LOG_INTERVAL_S:
                    break
                del self._denial_log[first]
            if claim in self._denial_log or len(self._denial_log) >= DENIAL_LOG_LIMIT:
                return
            self._denial_log[claim] = now
        LOG.warning("%d claimed_login=%r", status, claim)

    def server_bind(self) -> None:
        """Bind a private Unix listener or a numeric loopback address."""
        if self.settings.unix_socket is not None:
            self._listener_cleanup.enter_context(bind_unix_socket(self.socket, Path(self.settings.unix_socket)))
            return
        # HTTPServer.server_bind reverse-resolves the listener. This server
        # knows its numeric loopback address and has no use for a DNS name.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = cast(tuple[str, int], self.server_address[:2])

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        """Start a handler only if a connection slot is available."""
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(cast(socket.socket, request))
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # An interrupted handler startup still owes its connection slot.
            self.connections.release()
            raise

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: object
    ) -> None:
        """Serve a connection and release its slot on exit."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def handle_error(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        """Log an HTTP request failure without exposing request contents."""
        LOG.error("Web request failed")

    def server_close(self) -> None:
        """Stop the event streams and release the listener and socket path."""
        self.stopped.set()
        try:
            super().server_close()
        finally:
            self._listener_cleanup.close()


class WebHandler(BaseHTTPRequestHandler):
    """Authenticate users and translate HTTP requests to the local command protocol."""

    server_version = "SmartFire"
    sys_version = ""
    default_request_version = "HTTP/1.0"
    timeout = HTTP_TIMEOUT_S

    @property
    def web(self) -> WebServer:
        """Return the server with the shared web settings and budgets."""
        return cast(WebServer, self.server)

    def setup(self) -> None:
        """Set up bounded request-header and body reads."""
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(DeadlineReader(self.connection, time.monotonic() + HTTP_TIMEOUT_S))

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress the standard request-line log to protect sensitive data."""
        # The radio daemon audits commands. Request lines and headers can contain sensitive data.
        pass

    def end_headers(self) -> None:
        """Attach security and cache headers to every response."""
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def send_response(self, code: int, message: str | None = None) -> None:
        """Restore the write timeout and disallow headerless responses."""
        self.connection.settimeout(HTTP_TIMEOUT_S)
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        super().send_response(code, message)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Return standard handler errors as a JSON response."""
        self.reply_error(code, "http_error", HTTPStatus(code).phrase)

    def reply(self, status: int, content_type: str, data: bytes, headers: dict[str, str] | None = None) -> None:
        """Send a bounded response with its content type and size."""
        self.send_response(status)
        self.send_header(CONTENT_TYPE, content_type)
        self.send_header(CONNECTION, "close")
        self.send_header(CONTENT_LENGTH, str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def reply_json(self, status: int, data: dict[str, object], headers: dict[str, str] | None = None) -> None:
        """Send a JSON response with the supplied status and headers."""
        self.reply(status, f"{APPLICATION_JSON}; charset=utf-8", encode_line(data), headers)

    def reply_error(self, status: int, code: str, message: str, headers: dict[str, str] | None = None) -> None:
        """Send a JSON error envelope."""
        self.reply_json(status, {"ok": False, "error": {"code": code, "message": message}}, headers)

    def actor(self) -> str:
        """Return the authorized actor or raise an HTTP identity error."""
        login = self.web.dev_identity
        if login is None:
            values = self.headers.get_all(LOGIN_HEADER, [])
            if not values or values == [""]:
                raise HTTPError(HTTPStatus.UNAUTHORIZED, "unauthorized", "Tailscale identity required")
            if len(values) != 1 or values[0] not in self.web.settings.allowed_logins:
                raise HTTPError(HTTPStatus.FORBIDDEN, FORBIDDEN, "Login is not allowed")
            login = values[0]
        return ACTOR_PREFIX + login

    def command_request(self, op: str, actor: str) -> Request:
        """Check a same-origin POST and parse its bounded command body."""
        host = self.headers.get_all(HOST_HEADER, [])
        origin_host = host
        if self.web.settings.unix_socket is not None:
            # Serve sends Host: localhost over Unix sockets and sets the public host separately.
            origin_host = self.headers.get_all(FORWARDED_HOST_HEADER, host)
        origin = self.headers.get_all(ORIGIN_HEADER, [])
        scheme = self.headers.get_all(FORWARDED_PROTO_HEADER, ["http"])
        if (
            self.headers.get_all(COMMAND_HEADER, []) != ["1"]
            or len(host) != 1
            or HOST.fullmatch(host[0]) is None
            or len(origin_host) != 1
            or HOST.fullmatch(origin_host[0]) is None
            or scheme not in (["http"], ["https"])
            or origin != [f"{scheme[0]}://{origin_host[0]}"]
        ):
            raise HTTPError(HTTPStatus.FORBIDDEN, FORBIDDEN, "Same-origin command required")
        kinds = self.headers.get_all(CONTENT_TYPE, [])
        if len(kinds) != 1 or self.headers.get_content_type() != APPLICATION_JSON:
            raise HTTPError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_media_type", f"Expected {APPLICATION_JSON}")
        lengths = self.headers.get_all(CONTENT_LENGTH, [])
        if TRANSFER_ENCODING_HEADER in self.headers or len(lengths) != 1 or re.fullmatch(r"[0-9]+", lengths[0]) is None:
            raise HTTPError(HTTPStatus.BAD_REQUEST, BAD_REQUEST, "Expected one Content-Length")
        length = lengths[0].lstrip("0") or "0"
        if len(length) > BODY_LENGTH_DIGITS or int(length) > BODY_LIMIT:
            raise HTTPError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large", "Body exceeds 1 KiB")
        size = int(length)
        try:
            body = self.rfile.read(size)
        except TimeoutError as exc:
            raise HTTPError(HTTPStatus.REQUEST_TIMEOUT, "request_timeout", "Request body timed out") from exc
        try:
            if len(body) != size:
                raise BadRequest("incomplete body")
            args = decode_json(body)
            return parse_request(encode_line({"v": VERSION, "op": op, "actor": actor, "args": args}))
        except (ValueError, RecursionError) as exc:
            raise HTTPError(HTTPStatus.BAD_REQUEST, BAD_REQUEST, "Invalid command body") from exc

    def daemon_reply(self, request: Request) -> dict[str, Any]:
        """Send a command or convert an unavailable daemon to an HTTP error."""
        try:
            return exchange(self.web.settings.socket_path, request)
        except (OSError, ValueError, RecursionError) as exc:
            raise HTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE, "daemon_unavailable", "Could not get a reply from the controller"
            ) from exc

    def do_GET(self) -> None:
        """Dispatch a read request after authenticating it."""
        self.dispatch(post=False)

    def do_POST(self) -> None:
        """Dispatch a fireplace command after authenticating it."""
        self.dispatch(post=True)

    def dispatch(self, *, post: bool) -> None:
        """Route an authenticated request and send any HTTP error."""
        try:
            actor = self.actor()
            if post and self.path in COMMANDS:
                result = self.daemon_reply(self.command_request(COMMANDS[self.path], actor))
                self._reply_command(result)
            elif not post and self.path in ASSETS:
                name, content_type = ASSETS[self.path]
                self.reply(HTTPStatus.OK, content_type, (STATIC_DIR / name).read_bytes())
            elif not post and self.path == "/api/state":
                result = self.daemon_reply(Request(GET_STATE, actor))
                self._reply_command(result)
            elif not post and self.path == "/api/events":
                self.events(actor)
            elif not post and self.path == "/api/camera/snapshot":
                self.camera()
            else:
                raise HTTPError(HTTPStatus.NOT_FOUND, NOT_FOUND, "Not found")
        except HTTPError as exc:
            if exc.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                claims = self.headers.get_all(LOGIN_HEADER, [])
                claim = claims[0] if len(claims) == 1 and valid_login(claims[0]) else None
                self.web.log_denial(exc.status, claim)
            with suppress(OSError):
                self.reply_error(exc.status, exc.code, exc.message)
        except OSError:
            # The browser or Serve closed the downstream socket.
            return

    def _reply_command(self, result: dict[str, Any]) -> None:
        self.reply_json(HTTPStatus.OK if result["ok"] else HTTPStatus.CONFLICT, result)

    def events(self, actor: str) -> None:
        """Stream status changes and heartbeats until the connection closes."""
        if not self.web.event_slots.acquire(blocking=False):
            raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "events_busy", "Status stream is busy")
        try:
            request = Request(GET_STATE, actor)
            result = self.daemon_reply(request)
            if not result["ok"]:
                self._reply_command(result)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header(CONTENT_TYPE, "text/event-stream; charset=utf-8")
            self.send_header(CONNECTION, "close")
            self.end_headers()
            previous = None
            heartbeat_at = time.monotonic() + HEARTBEAT_S
            while True:
                status = result["status"]
                if status != previous:
                    self.wfile.write(b"event: status\ndata: " + encode_line(status) + b"\n")
                    previous = status
                if time.monotonic() >= heartbeat_at:
                    self.wfile.write(b": heartbeat\n\n")
                    heartbeat_at = time.monotonic() + HEARTBEAT_S
                if self.web.stopped.wait(EVENT_POLL_S):
                    return
                try:
                    result = self.daemon_reply(request)
                except HTTPError:
                    return  # EventSource reconnects on close.
                if not result["ok"]:
                    return
        finally:
            self.web.event_slots.release()

    def camera(self) -> None:
        """Relay a fresh camera snapshot within the camera connection budget."""
        address = self.web.settings.camera
        if address is None:
            raise HTTPError(HTTPStatus.NOT_FOUND, NOT_FOUND, "No camera configured")
        if not self.web.camera_slots.acquire(blocking=False):
            raise HTTPError(HTTPStatus.SERVICE_UNAVAILABLE, "camera_busy", "Camera is busy")
        try:
            try:
                frame = fetch_snapshot(address)
            except CameraError as exc:
                self.reply_error(
                    HTTPStatus.SERVICE_UNAVAILABLE, "camera_unavailable", str(exc), {CAMERA_ONLINE_HEADER: "false"}
                )
                return
            self.reply(
                HTTPStatus.OK,
                IMAGE_JPEG,
                frame.jpeg,
                {
                    CAMERA_FETCHED_HEADER: frame.fetched_at,
                    CAMERA_ONLINE_HEADER: "true",
                    CAMERA_AGE_HEADER: f"{frame.age_s:.3f}",
                },
            )
        finally:
            self.web.camera_slots.release()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Serve bounded Unix socket sessions with an OS-level peer check.

Peer and schema errors become protocol replies. Disconnects end the session
and listener startup errors propagate to the daemon entry point.
"""

from __future__ import annotations

import grp
import logging
import os
import pwd
import socket
import socketserver
import struct
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Lock, Thread
from typing import cast

from ..local_socket import remove_stale_socket, socket_lock_path
from ..protocol import LINE_END_BYTES, LINE_LIMIT, BadRequest, encode_line, parse_request
from .config import COMMAND_GROUP
from .storage import exclusive_file
from .supervisor import Supervisor

LOG = logging.getLogger(__name__)
PEER_OPTION: int | None = getattr(socket, "SO_PEERCRED", None)
CREDENTIALS = struct.Struct("iII")
COMMAND_READ_TIMEOUT_S = 5.0
COMMAND_SOCKET_MODE = 0o660
SERVER_POLL_S = 0.1
Peer = tuple[int, int]


def peer_credentials(connection: socket.socket) -> Peer | None:
    """Read the Linux peer's UID and GID when credentials are available."""
    if PEER_OPTION is None:
        return None
    try:
        data = connection.getsockopt(socket.SOL_SOCKET, PEER_OPTION, CREDENTIALS.size)
        _, uid, gid = CREDENTIALS.unpack(data)
    except (OSError, struct.error):
        return None
    return uid, gid


def check_peer(peer: Peer | None, group: int | None) -> bool:
    """Apply the command socket's peer and group authorization rules."""
    if peer is None:
        return PEER_OPTION is None
    uid, gid = peer
    if uid in (0, os.geteuid()):
        return True
    if group is None:
        return False
    if gid == group:
        return True
    try:
        user = pwd.getpwuid(uid)
        return group in os.getgrouplist(user.pw_name, user.pw_gid)
    except (OSError, KeyError):
        return False


def _uid(peer: Peer | None) -> int | None:
    return None if peer is None else peer[0]


class CommandHandler(socketserver.StreamRequestHandler):
    """Serve newline-delimited requests from one authorized peer."""

    timeout = COMMAND_READ_TIMEOUT_S

    def handle(self) -> None:
        """Check the peer and reply until EOF, invalid framing, or disconnect."""
        server = cast(CommandServer, self.server)
        peer = cast(Peer | None, self.client_address)
        uid = _uid(peer)
        try:
            if not check_peer(peer, server.group):
                self._reply(server, None, uid)
                return
            while line := self.rfile.readline(LINE_LIMIT + 1):
                if not self._reply(server, line, uid) or len(line) > LINE_LIMIT or not line.endswith(LINE_END_BYTES):
                    return
        except (OSError, CancelledError):
            # The connection or its submitted command has already been closed.
            return

    def _reply(self, server: CommandServer, line: bytes | None, uid: int | None) -> bool:
        try:
            pending = server.commands.submit(server.process_line, line, uid)
        except RuntimeError:
            return False  # The command worker has shut down.
        self.wfile.write(encode_line(pending.result()))
        return True


class CommandServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Bound simultaneous connections and dispatch commands through one worker."""

    daemon_threads = True
    request_queue_size = 32

    def __init__(self, path: Path, supervisor: Supervisor, group: int | None) -> None:
        self.supervisor = supervisor
        self.group = group
        self.clients: Counter[int | None] = Counter()
        self.client_lock = Lock()
        super().__init__(str(path), CommandHandler, bind_and_activate=False)
        self.commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix="smartfire-command")

    def process_line(self, line: bytes | None, uid: int | None) -> dict[str, object]:
        """Record a peer denial or validate and dispatch one request."""
        if line is None:
            return self.supervisor.forbidden(uid)
        try:
            request = parse_request(line)
        except BadRequest as exc:
            return self.supervisor.bad_request(uid, str(exc))
        return self.supervisor.request(request, uid)

    def process_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        """Reserve a slot for the peer before starting its handler."""
        # Read the kernel identity before admitting the connection. Group database lookups stay in the handler.
        peer = peer_credentials(cast(socket.socket, request))
        uid = _uid(peer)
        if not self._reserve(uid):
            self.shutdown_request(request)
            return
        try:
            # The Unix client address is unused. Pass the credentials to the handler as its context.
            super().process_request(request, peer)
        except BaseException:
            # Release the reservation even if creating the worker thread is interrupted.
            self._release(uid)
            raise

    def process_request_thread(
        self, request: socket.socket | tuple[bytes, socket.socket], client_address: object
    ) -> None:
        """Handle one connection and always release its reservation."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(_uid(cast(Peer | None, client_address)))

    def _reserve(self, uid: int | None) -> bool:
        with self.client_lock:
            if sum(self.clients.values()) >= self.request_queue_size or (
                uid is not None and self.clients[uid] >= self.request_queue_size // 2
            ):
                return False
            self.clients[uid] += 1
            return True

    def _release(self, uid: int | None) -> None:
        with self.client_lock:
            self.clients[uid] -= 1
            if self.clients[uid] == 0:
                del self.clients[uid]

    def server_close(self) -> None:
        """Drain the command worker and close the listener."""
        self.commands.shutdown(cancel_futures=True)
        super().server_close()

    def handle_error(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        """Log a connection failure without exposing request contents."""
        LOG.error("command connection failed")


@contextmanager
def command_socket(path: Path, supervisor: Supervisor, *, simulate: bool) -> Iterator[CommandServer]:
    """Bind the protected command socket and remove it on exit."""
    group = None if simulate else grp.getgrnam(COMMAND_GROUP).gr_gid
    if PEER_OPTION is None:
        LOG.warning("peer credentials unavailable, relying on command socket permissions")
    path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_file(socket_lock_path(path)):
        remove_stale_socket(path, label="command")
        with CommandServer(path, supervisor, group) as server:
            server.server_bind()
            try:
                path.chmod(COMMAND_SOCKET_MODE)
                if group is not None:
                    os.chown(path, -1, group)
                server.server_activate()
                yield server
            finally:
                with suppress(FileNotFoundError):
                    path.unlink()


@contextmanager
def serve(server: CommandServer) -> Iterator[None]:
    """Run the listener in a background thread until the context exits."""
    thread = Thread(
        target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_S}, name="smartfire-socket", daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        server.shutdown()
        thread.join()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Local settings for the HTTP service."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from .. import CONFIG_DIR
from ..local_socket import MAX_TCP_PORT, MAX_UNIX_PATH_BYTES
from ..protocol import ACTOR_LIMIT, DEFAULT_SOCKET

CONFIG_PATH = CONFIG_DIR / "web.toml"
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8080
DEFAULT_HTTP_PORT = 80
ACTOR_PREFIX = "tailscale:"
LOGIN_LIMIT = ACTOR_LIMIT - len(ACTOR_PREFIX)
ALLOWLIST_LIMIT = 64
CAMERA_URL_LIMIT = 256
CAMERA_ORIGIN_ERROR = "camera_url must be a loopback HTTP origin"
IPV6_VERSION = 6


def valid_login(login: object) -> bool:
    """Check that a login can be represented as a command actor."""
    return (
        isinstance(login, str)
        and 1 <= len(login) <= LOGIN_LIMIT
        and login.isascii()
        and login.isprintable()
        and " " not in login
        and "," not in login
    )


def loopback(host: str) -> str:
    """Resolve localhost or validate a numeric loopback address."""
    if host == "localhost":
        return DEFAULT_BIND
    address = ip_address(host)
    if not address.is_loopback or (address.version == IPV6_VERSION and str(address) != "::1"):
        raise ValueError("only a loopback address is allowed")
    return str(address)


@dataclass(frozen=True)
class CameraAddress:
    """Hold the validated loopback address of the camera service."""

    host: str
    port: int


def camera_address(value: object) -> CameraAddress:
    """Parse a camera origin and reject anything outside loopback HTTP."""
    if (
        not isinstance(value, str)
        or len(value) > CAMERA_URL_LIMIT
        or any(not character.isprintable() or character.isspace() for character in value)
    ):
        raise ValueError(CAMERA_ORIGIN_ERROR)
    url = urlsplit(value)
    host, port = url.hostname, url.port
    if url.scheme != "http" or not host or url.path not in ("", "/") or "?" in value or "#" in value:
        raise ValueError(CAMERA_ORIGIN_ERROR)
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    if url.netloc.lower() != authority or port == 0:
        raise ValueError(CAMERA_ORIGIN_ERROR)
    return CameraAddress(loopback(host), port or DEFAULT_HTTP_PORT)


@dataclass(frozen=True)
class Settings:
    """Configure local web ingress, the command socket, and the optional camera."""

    socket_path: str = DEFAULT_SOCKET
    port: int = DEFAULT_PORT
    allowed_logins: frozenset[str] = frozenset()
    camera: CameraAddress | None = None
    unix_socket: str | None = None


def _socket_path(value: object, key: str) -> str:
    if (
        not isinstance(value, str)
        or not value.isprintable()
        or not Path(value).is_absolute()
        or len(value.encode("utf-8")) > MAX_UNIX_PATH_BYTES
    ):
        raise ValueError(f"{key} must be an absolute Unix socket path of at most {MAX_UNIX_PATH_BYTES} bytes")
    return value


def load_settings(path: Path) -> Settings:
    """Load strict web settings or return defaults for a missing file."""
    try:
        with path.open("rb") as stream:
            values = tomllib.load(stream)
    except FileNotFoundError:
        return Settings()
    if set(values) - {"socket", "port", "allowed_logins", "camera_url", "unix_socket"}:
        raise ValueError("unknown web configuration key")
    socket_path = _socket_path(values.get("socket", DEFAULT_SOCKET), "socket")
    unix_socket = _socket_path(values["unix_socket"], "unix_socket") if "unix_socket" in values else None
    port = values.get("port", DEFAULT_PORT)
    if type(port) is not int or not 1 <= port <= MAX_TCP_PORT:
        raise ValueError(f"port must be an integer in 1..{MAX_TCP_PORT}")
    logins = values.get("allowed_logins", [])
    if (
        not isinstance(logins, list)
        or len(logins) > ALLOWLIST_LIMIT
        or any(not valid_login(login) for login in logins)
        or len(set(logins)) != len(logins)
    ):
        raise ValueError(f"allowed_logins must contain up to {ALLOWLIST_LIMIT} distinct printable login names")
    camera = camera_address(values["camera_url"]) if "camera_url" in values else None
    return Settings(socket_path, port, frozenset(logins), camera, unix_socket)

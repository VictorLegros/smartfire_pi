# SPDX-License-Identifier: GPL-3.0-or-later
import os
import socket
import stat

import pytest

from smartfire_service.web import main
from smartfire_service.web.config import Settings
from smartfire_service.web.server import WebServer

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Unix ingress requires POSIX socket permissions")


def test_unix_listener_uses_private_socket_and_removes_it_on_close(short_socket):
    with WebServer("127.0.0.1", Settings(unix_socket=str(short_socket))) as server:
        entry = short_socket.lstat()
        assert stat.S_ISSOCK(entry.st_mode)
        assert stat.S_IMODE(entry.st_mode) == 0o600
        assert entry.st_uid == os.geteuid()
        assert server.socket.family == socket.AF_UNIX
        assert server.socket.getsockname() == str(short_socket)
    assert not short_socket.exists()


def test_unix_listener_preserves_live_socket_and_replaces_stale_socket(short_socket):
    settings = Settings(unix_socket=str(short_socket))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as existing:
        existing.bind(str(short_socket))
        existing.listen()
        entry = short_socket.lstat()
        with pytest.raises(OSError, match="in use"), WebServer("127.0.0.1", settings):
            pytest.fail("Live socket was replaced")
        assert short_socket.lstat().st_ino == entry.st_ino

    with WebServer("127.0.0.1", settings), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(str(short_socket))
    assert not short_socket.exists()


def test_unix_socket_refuses_symlink_or_regular_file(short_socket):
    settings = Settings(unix_socket=str(short_socket))
    short_socket.write_text("keep")
    with pytest.raises(OSError, match="occupied"), WebServer("127.0.0.1", settings):
        pytest.fail("Regular file was replaced")
    assert short_socket.read_text() == "keep"

    target = short_socket.with_name("target")
    short_socket.rename(target)
    short_socket.symlink_to(target)
    with pytest.raises(OSError, match="occupied"), WebServer("127.0.0.1", settings):
        pytest.fail("Symlink was replaced")
    assert short_socket.is_symlink()
    assert target.read_text() == "keep"


def test_unix_socket_permissions_and_lock_precede_listen_and_failed_start_cleans_up(short_socket, monkeypatch):
    settings = Settings(unix_socket=str(short_socket))
    activate = WebServer.server_activate

    def fail_activation(server):
        monkeypatch.setattr(WebServer, "server_activate", activate)
        assert stat.S_IMODE(short_socket.lstat().st_mode) == 0o600
        with pytest.raises(BlockingIOError), WebServer("127.0.0.1", settings):
            pytest.fail("Another server claimed the socket during startup")
        raise OSError("test listen failure")

    monkeypatch.setattr(WebServer, "server_activate", fail_activation)
    with pytest.raises(OSError, match="test listen failure"), WebServer("127.0.0.1", settings):
        pytest.fail("Server activated despite injected failure")
    assert not short_socket.exists()
    with WebServer("127.0.0.1", settings):
        assert short_socket.exists()


def test_unix_socket_cleanup_preserves_replacement(short_socket):
    with WebServer("127.0.0.1", Settings(unix_socket=str(short_socket))):
        short_socket.rename(short_socket.with_name("old"))
        short_socket.write_text("keep")
    assert short_socket.read_text() == "keep"


def test_dev_identity_refused_with_unix_socket(short_socket, caplog):
    config = short_socket.with_name("web.toml")
    config.write_text(f'unix_socket = "{short_socket}"\n')
    assert main(["--config", str(config), "--dev-identity", "test"]) == 1
    assert "--dev-identity requires loopback TCP" in caplog.text
    assert "DEVELOPMENT IDENTITY ENABLED" not in caplog.text
    assert not short_socket.exists()

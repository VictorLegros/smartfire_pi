# SPDX-License-Identifier: GPL-3.0-or-later
import os
import socket
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPConnection
from threading import Thread

import pytest

from smartfire_service.web import server
from smartfire_service.web.config import Settings

LOGIN = "operator@example.test"
PROXY_HOST = "smartfire.example.test"


class UnixHTTPConnection(HTTPConnection):
    def __init__(self, path):
        super().__init__(PROXY_HOST, timeout=2)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


@contextmanager
def running(httpd):
    with httpd:
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield httpd
        finally:
            httpd.shutdown()
            thread.join()


@pytest.fixture
def web(tmp_path, request):
    unix_socket = None
    if getattr(request, "param", None) == "unix":
        if os.name != "posix":
            pytest.skip("Unix ingress requires POSIX socket permissions")
        unix_socket = str(request.getfixturevalue("short_socket"))

    @contextmanager
    def start(*, settings=None, dev_identity=None):
        settings = settings or Settings(socket_path=str(tmp_path / "missing"), allowed_logins=frozenset({LOGIN}))
        settings = replace(settings, port=0, unix_socket=unix_socket)
        with running(server.WebServer("127.0.0.1", settings, dev_identity=dev_identity)) as httpd:
            yield httpd

    return start


@pytest.fixture
def connection():
    @contextmanager
    def connect(httpd):
        if httpd.settings.unix_socket is None:
            client = HTTPConnection("127.0.0.1", httpd.server_port, timeout=2)
        else:
            client = UnixHTTPConnection(httpd.settings.unix_socket)
        try:
            yield client
        finally:
            client.close()

    return connect


@pytest.fixture
def post_headers():
    def headers(httpd, **changes):
        values = {
            "Tailscale-User-Login": LOGIN,
            "X-Smartfire": "1",
            "Content-Type": "application/json",
        }
        if httpd.settings.unix_socket is None:
            values["Origin"] = f"http://127.0.0.1:{httpd.server_port}"
        else:
            values.update(
                {
                    "Host": "localhost",
                    "Origin": f"https://{PROXY_HOST}",
                    "X-Forwarded-Host": PROXY_HOST,
                    "X-Forwarded-Proto": "https",
                }
            )
        values.update(changes)
        return {key: value for key, value in values.items() if value is not None}

    return headers


@pytest.fixture
def security_headers():
    def check(reply):
        policy = reply.getheader("Content-Security-Policy")
        assert "default-src 'self'" in policy
        assert "frame-ancestors 'none'" in policy
        assert "'unsafe-inline'" not in policy
        assert reply.getheader("X-Content-Type-Options") == "nosniff"
        assert reply.getheader("Referrer-Policy") == "no-referrer"
        assert reply.getheader("Cache-Control") == "no-store"
        assert reply.getheader("Access-Control-Allow-Origin") is None

    return check

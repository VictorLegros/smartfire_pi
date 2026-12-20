# SPDX-License-Identifier: GPL-3.0-or-later
import json
from contextlib import contextmanager, suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer
from threading import Event, Thread
from time import sleep

import pytest

from smartfire_service.protocol import response
from smartfire_service.web import camera, server
from smartfire_service.web.config import CameraAddress, Settings

JPEG = b"\xff\xd8fake JPEG\xff\xd9"
SNAPSHOT = "/api/camera/snapshot"
AUTH = {"Tailscale-User-Login": "operator@example.test"}


@pytest.fixture
def camera_upstream():
    @contextmanager
    def start(
        *,
        state_online=True,
        frame_online=True,
        age=0.25,
        failure=None,
        grab_header=None,
        delay=None,
        pause=0,
        drip=None,
    ):
        requested = []
        photo_started = Event()

        class CameraHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                if pause:
                    sleep(pause)
                if self.path == "/state":
                    state = {"ok": True, "result": {"source": {"online": state_online}}}
                    self.send_response(500 if failure == "state" else 200)
                    self.send_header("Content-Type", "application/json")
                    payload = json.dumps(state).encode()
                else:
                    photo_started.set()
                    if delay is not None:
                        delay.wait(3)
                    self.send_response({"snapshot": 500, "redirect": 302}.get(failure, 200))
                    if failure == "redirect":
                        self.send_header("Location", "/unexpected")
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("X-UStreamer-Online", "true" if frame_online else "false")
                    self.send_header("X-UStreamer-Send-Timestamp", "200.0")
                    if failure != "no_timestamp":
                        self.send_header(grab_header or "X-UStreamer-Grab-Timestamp", str(200 - age))
                    payload = b"<html>" if failure == "invalid_jpeg" else JPEG
                length = len(payload) if failure != "oversize" else 3 * 1024 * 1024
                self.send_header("Content-Length", str(length))
                with suppress(OSError):
                    if self.path == "/snapshot" and drip == "headers":
                        self.flush_headers()
                        self.wfile.write(b"X-Drip: ")
                        for _ in range(5):
                            sleep(0.15)
                            self.wfile.write(b"x")
                        self.wfile.write(b"\r\n\r\n")
                    else:
                        self.end_headers()
                    if self.path == "/snapshot" and drip == "body":
                        for byte in payload:
                            sleep(0.10)
                            self.wfile.write(bytes([byte]))
                    else:
                        self.wfile.write(payload)

            def log_message(self, format, *args):
                pass

        with ThreadingTCPServer(("127.0.0.1", 0), CameraHandler) as upstream:
            worker = Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                address = CameraAddress("127.0.0.1", upstream.server_address[1])
                yield Settings(allowed_logins=frozenset(AUTH.values()), camera=address), requested, photo_started
            finally:
                upstream.shutdown()
                worker.join()

    return start


def test_unconfigured_camera_returns_404(web, connection, security_headers):
    with web() as httpd, connection(httpd) as client:
        client.request("GET", SNAPSHOT, headers=AUTH)
        with client.getresponse() as reply:
            assert reply.status == 404
            security_headers(reply)


@pytest.mark.parametrize("grab_header", ["X-UStreamer-Grab-Timestamp", "X-UStreamer-Grab-Begin-Timestamp"])
def test_camera_jpeg_carries_fetch_time_and_real_age(web, connection, camera_upstream, security_headers, grab_header):
    with (
        camera_upstream(grab_header=grab_header) as (settings, requested, _),
        web(settings=settings) as httpd,
        connection(httpd) as client,
    ):
        client.request("GET", SNAPSHOT, headers=AUTH)
        with client.getresponse() as reply:
            assert reply.status == 200
            assert reply.headers.get_content_type() == "image/jpeg"
            assert reply.getheader("X-Camera-Online") == "true"
            assert datetime.fromisoformat(reply.getheader("X-Camera-Fetched-At")).utcoffset().total_seconds() == 0
            assert 0.25 <= float(reply.getheader("X-Camera-Age-S")) < 5
            assert reply.read() == JPEG
            security_headers(reply)
    assert requested == ["/state", "/snapshot"]


@pytest.mark.parametrize(
    ("options", "snapshot_requested"),
    [
        ({"state_online": False}, False),
        ({"failure": "state"}, False),
        ({"failure": "oversize"}, False),
        ({"frame_online": False}, True),
        ({"failure": "snapshot"}, True),
        ({"failure": "redirect"}, True),
        ({"failure": "invalid_jpeg"}, True),
        ({"failure": "no_timestamp"}, True),
        ({"age": 30}, True),
        ({"age": -5}, True),
        ({"age": float("nan")}, True),
    ],
)
def test_camera_errors_keep_placeholders_and_stale_frames_out(
    web, connection, camera_upstream, security_headers, options, snapshot_requested
):
    with (
        camera_upstream(**options) as (settings, requested, _),
        web(settings=settings) as httpd,
        connection(httpd) as client,
    ):
        client.request("GET", SNAPSHOT, headers=AUTH)
        with client.getresponse() as reply:
            assert reply.status == 503
            assert reply.getheader("X-Camera-Online") == "false"
            assert json.load(reply)["error"]["code"] == "camera_unavailable"
            security_headers(reply)
    assert requested == (["/state", "/snapshot"] if snapshot_requested else ["/state"])


def test_camera_upstream_unreachable(web, connection, camera_upstream):
    with camera_upstream() as (settings, _, _):
        pass  # Use the address of the closed ephemeral test server.
    with web(settings=settings) as httpd, connection(httpd) as client:
        client.request("GET", SNAPSHOT, headers=AUTH)
        with client.getresponse() as reply:
            assert reply.status == 503
            assert json.load(reply)["error"]["code"] == "camera_unavailable"


@pytest.mark.parametrize("options", [{"pause": 0.40}, {"drip": "headers"}, {"drip": "body"}])
def test_camera_deadline_spans_both_requests_headers_and_body(camera_upstream, monkeypatch, options):
    monkeypatch.setattr(camera, "UPSTREAM_TIMEOUT_S", 0.6)
    with camera_upstream(**options) as (settings, requested, _):
        with pytest.raises(camera.CameraError) as error:
            camera.fetch_snapshot(settings.camera)
        assert isinstance(error.value.__cause__, TimeoutError)
        assert requested == ["/state", "/snapshot"]


def test_camera_wait_does_not_delay_off(web, connection, post_headers, camera_upstream, monkeypatch):
    release_camera = Event()
    monkeypatch.setattr(
        server, "exchange", lambda path, command: response({"state": {"power": False}, "op": command.op})
    )
    with (
        camera_upstream(delay=release_camera) as (settings, _, started),
        web(settings=settings) as httpd,
        connection(httpd) as camera,
        connection(httpd) as controller,
    ):
        camera.request("GET", SNAPSHOT, headers=AUTH)
        try:
            assert started.wait(1)
            controller.request("POST", "/api/off", b"{}", post_headers(httpd))
            with controller.getresponse() as reply:
                assert reply.status == 200
                result = json.load(reply)
                assert result["status"]["op"] == "off"
        finally:
            release_camera.set()
        with camera.getresponse() as reply:
            assert reply.status == 200

# SPDX-License-Identifier: GPL-3.0-or-later
import json
from contextlib import ExitStack

import pytest

from smartfire_service.protocol import Request, response
from smartfire_service.web import main, server

LOGIN = "operator@example.test"
SAME_ORIGIN = ("forbidden", "Same-origin command required")
BAD_LENGTH = ("bad_request", "Expected one Content-Length")
INVALID_BODY = ("bad_request", "Invalid command body")


def assert_refusal(reply, status, error):
    code, message = error
    assert reply.status == status
    assert json.load(reply) == {"ok": False, "error": {"code": code, "message": message}}


@pytest.mark.parametrize("path", ["/", "/static/app.js", "/api/state", "/api/events", "/api/camera/snapshot"])
@pytest.mark.parametrize(("login", "code"), [(None, 401), ("other@example.test", 403)])
@pytest.mark.parametrize("web", ["tcp", "unix"], indirect=True)
def test_auth_on_every_read_route(web, connection, security_headers, path, login, code):
    with web() as httpd, connection(httpd) as client:
        client.request("GET", path, headers={"Tailscale-User-Login": login} if login else {})
        with client.getresponse() as reply:
            assert reply.status == code
            security_headers(reply)


@pytest.mark.parametrize(("error", "http_code"), [(None, 200), ("stopping", 409)])
def test_state_reply_preserves_daemon_payload_and_http_code(web, connection, monkeypatch, error, http_code):
    expected = response({"state": None}, error, "The daemon is stopping" if error else "")
    exchanged = []

    def exchange(path, request):
        exchanged.append(request)
        return expected

    monkeypatch.setattr(server, "exchange", exchange)
    with web() as httpd, connection(httpd) as client:
        client.request("GET", "/api/state", headers={"Tailscale-User-Login": LOGIN})
        with client.getresponse() as reply:
            assert reply.status == http_code
            assert json.load(reply) == expected
    assert exchanged == [Request("get_state", f"tailscale:{LOGIN}")]


def test_denial_logs_are_limited_per_claim_and_omit_other_request_data(web, connection, post_headers, caplog):
    with web() as httpd, connection(httpd) as client:
        for login, code in [(None, 401), (None, 401), ("outside@example.test", 403), ("outside@example.test", 403)]:
            client.request("GET", "/private-path", headers=post_headers(httpd, **{"Tailscale-User-Login": login}))
            with client.getresponse() as reply:
                assert reply.status == code
        headers = post_headers(httpd, Origin="https://other.example.test", **{"Content-Length": "2"})
        client.request("POST", "/api/off", headers=headers)
        with client.getresponse() as reply:
            assert_refusal(reply, 403, SAME_ORIGIN)

    assert [(record.levelname, record.message) for record in caplog.records] == [
        ("WARNING", "401 claimed_login=None"),
        ("WARNING", "403 claimed_login='outside@example.test'"),
        ("WARNING", f"403 claimed_login='{LOGIN}'"),
    ]


def test_denial_log_expires_entries_without_evicting_active_claims(web, monkeypatch, caplog):
    now = 0.0
    monkeypatch.setattr(server.time, "monotonic", lambda: now)
    monkeypatch.setattr(server, "DENIAL_LOG_LIMIT", 2)
    with web() as httpd:
        httpd.log_denial(403, "first")
        now = 30.0
        httpd.log_denial(403, "second")
        httpd.log_denial(403, "third")
        httpd.log_denial(403, "first")
        now = 59.9
        httpd.log_denial(403, "first")
        now = 60.0
        httpd.log_denial(403, "first")
        httpd.log_denial(403, "second")
    assert [record.message for record in caplog.records] == [
        "403 claimed_login='first'",
        "403 claimed_login='second'",
        "403 claimed_login='first'",
    ]


@pytest.mark.parametrize(
    ("headers", "body", "status", "error"),
    [
        ({"Tailscale-User-Login": None}, b"{}", 401, ("unauthorized", "Tailscale identity required")),
        ({"Tailscale-User-Login": "other@example.test"}, b"{}", 403, ("forbidden", "Login is not allowed")),
        ({"X-Smartfire": None}, b"{}", 403, SAME_ORIGIN),
        ({"X-Smartfire": "yes"}, b"{}", 403, SAME_ORIGIN),
        ({"Origin": "https://other.example.test"}, b"{}", 403, SAME_ORIGIN),
        ({"Origin": None}, b"{}", 403, SAME_ORIGIN),
        ({"Origin": "null"}, b"{}", 403, SAME_ORIGIN),
        (
            {"Host": "user@example.test", "Origin": "http://user@example.test"},
            b"{}",
            403,
            SAME_ORIGIN,
        ),
        ({"Content-Type": "text/plain"}, b"{}", 415, ("unsupported_media_type", "Expected application/json")),
        ({"Content-Type": None}, b"{}", 415, ("unsupported_media_type", "Expected application/json")),
        ({}, b" " * 1025, 413, ("body_too_large", "Body exceeds 1 KiB")),
        ({}, b'{"field":"flame","delta":-1,"extra":0}', 400, INVALID_BODY),
        ({}, b'{"field":"flame","delta":1,"delta":-1}', 400, INVALID_BODY),
        ({}, b'{"field":"flame","delta":true}', 400, INVALID_BODY),
        ({}, b'{"field":"flame","delta":NaN}', 400, INVALID_BODY),
        ({}, b'{"field":"flame","delta":2}', 400, INVALID_BODY),
        ({}, b'{"field":[],"delta":1}', 400, INVALID_BODY),
        ({}, b"[]", 400, INVALID_BODY),
        ({}, b"{}", 400, INVALID_BODY),
        ({}, b"\xff", 400, INVALID_BODY),
        ({"Transfer-Encoding": "chunked"}, b"{}", 400, BAD_LENGTH),
        ({"Content-Length": "-1"}, b"{}", 400, BAD_LENGTH),
    ],
)
@pytest.mark.parametrize("web", ["tcp", "unix"], indirect=True)
def test_post_rejections_never_contact_daemon(
    web, connection, post_headers, security_headers, monkeypatch, headers, body, status, error
):
    def unexpected(*args):
        pytest.fail("Rejected request reached the daemon")

    monkeypatch.setattr(server, "exchange", unexpected)
    with web() as httpd, connection(httpd) as client:
        request_headers = post_headers(httpd, **headers)
        # A header refusal may close the connection before a separate body write.
        if error != INVALID_BODY:
            if "Transfer-Encoding" not in request_headers:
                request_headers.setdefault("Content-Length", str(len(body)))
            body = None
        client.request("POST", "/api/step", body, request_headers)
        with client.getresponse() as reply:
            assert_refusal(reply, status, error)
            security_headers(reply)


@pytest.mark.parametrize(
    "duplicate", ["Host", "Origin", "Tailscale-User-Login", "X-Smartfire", "Content-Length", "X-Forwarded-Proto"]
)
@pytest.mark.parametrize("web", ["tcp", "unix"], indirect=True)
def test_duplicate_headers_refused(web, connection, post_headers, monkeypatch, duplicate):
    def unexpected(*args):
        pytest.fail("Ambiguous request reached the daemon")

    monkeypatch.setattr(server, "exchange", unexpected)
    with web() as httpd, connection(httpd) as client:
        headers = post_headers(httpd, **{"Content-Length": "2"})
        if "Host" not in headers:
            headers["Host"] = f"127.0.0.1:{httpd.server_port}"
        headers.setdefault("X-Forwarded-Proto", "http")
        client.putrequest("POST", "/api/off", skip_host=True)
        for key, value in headers.items():
            client.putheader(key, value)
        client.putheader(duplicate, headers[duplicate])
        client.endheaders()
        with client.getresponse() as reply:
            errors = {
                "Content-Length": (400, BAD_LENGTH),
                "Tailscale-User-Login": (403, ("forbidden", "Login is not allowed")),
            }
            assert_refusal(reply, *errors.get(duplicate, (403, SAME_ORIGIN)))


def test_tcp_ignores_forwarded_host(web, connection, post_headers, monkeypatch):
    def unexpected(*args):
        pytest.fail("Rejected request reached the daemon")

    monkeypatch.setattr(server, "exchange", unexpected)
    with web() as httpd, connection(httpd) as client:
        headers = post_headers(
            httpd,
            Origin="https://other.example.test",
            **{"X-Forwarded-Host": "other.example.test", "X-Forwarded-Proto": "https", "Content-Length": "2"},
        )
        client.request("POST", "/api/off", headers=headers)
        with client.getresponse() as reply:
            assert_refusal(reply, 403, SAME_ORIGIN)


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("/", "text/html"),
        ("/static/app.js", "text/javascript"),
        ("/static/app.css", "text/css"),
        ("/static/app.webmanifest", "application/manifest+json"),
        ("/static/icon.svg", "image/svg+xml"),
    ],
)
@pytest.mark.parametrize("web", ["tcp", "unix"], indirect=True)
def test_static_asset_allowlist_serves_expected_types(web, connection, security_headers, path, kind):
    with web() as httpd, connection(httpd) as client:
        client.request("GET", path, headers={"Tailscale-User-Login": LOGIN})
        with client.getresponse() as reply:
            assert reply.status == 200
            assert reply.headers.get_content_type() == kind
            assert reply.read()
            security_headers(reply)


@pytest.mark.parametrize("path", ["/static/../", "/static/../app.js", "/static/%2e%2e/app.js", "/static/app.js/.."])
def test_static_traversal_is_rejected(web, connection, security_headers, path):
    with web() as httpd, connection(httpd) as client:
        client.request("GET", path, headers={"Tailscale-User-Login": LOGIN})
        with client.getresponse() as reply:
            assert reply.status == 404
            security_headers(reply)


def test_unhandled_method_carries_security_headers(web, connection, security_headers):
    with web() as httpd, connection(httpd) as client:
        client.request("OPTIONS", "/api/off")
        with client.getresponse() as reply:
            assert reply.status == 501
            security_headers(reply)


@pytest.mark.parametrize(
    ("op", "body", "request_expected"),
    [
        ("turn_on", b"{}", Request("turn_on", f"tailscale:{LOGIN}")),
        ("off", b"{}" + b" " * 1022, Request("off", f"tailscale:{LOGIN}")),
        ("check_in", b"{}", Request("check_in", f"tailscale:{LOGIN}")),
        ("step", b'{"field":"flame","delta":-1}', Request("step", f"tailscale:{LOGIN}", "flame", -1)),
    ],
)
@pytest.mark.parametrize("web", ["tcp", "unix"], indirect=True)
def test_proxied_https_uses_socket_schema_and_verified_actor(
    web, connection, post_headers, security_headers, monkeypatch, op, body, request_expected
):
    seen = []

    def echo(path, command):
        seen.append(command)
        return response({"state": None})

    monkeypatch.setattr(server, "exchange", echo)
    with web() as httpd, connection(httpd) as client:
        headers = post_headers(httpd)
        if httpd.settings.unix_socket is None:
            headers.update(
                {
                    "Host": "smartfire.example.test",
                    "Origin": "https://smartfire.example.test",
                    "X-Forwarded-Proto": "https",
                }
            )
        client.request("POST", f"/api/{op}", body, headers)
        with client.getresponse() as reply:
            assert reply.status == 200
            assert json.load(reply) == response({"state": None})
            security_headers(reply)
        assert seen == [request_expected]


@pytest.mark.parametrize("web", ["unix"], indirect=True)
@pytest.mark.parametrize(
    "changes",
    [
        {"X-Forwarded-Proto": None},
        {"X-Forwarded-Proto": "http"},
        {"X-Forwarded-Host": "other.example.test"},
        {"X-Forwarded-Host": "smartfire.example.test,other.example.test"},
        {"X-Forwarded-Host": ""},
        {"Origin": "https://localhost"},
        {"Host": "user@localhost"},
    ],
)
def test_unix_csrf_validates_authority_and_scheme(web, connection, post_headers, monkeypatch, changes):
    def unexpected(*args):
        pytest.fail("Rejected request reached the daemon")

    monkeypatch.setattr(server, "exchange", unexpected)
    with web() as httpd, connection(httpd) as client:
        headers = post_headers(httpd, **changes, **{"Content-Length": "2"})
        client.request("POST", "/api/off", headers=headers)
        with client.getresponse() as reply:
            assert_refusal(reply, 403, SAME_ORIGIN)


@pytest.mark.parametrize("web", ["unix"], indirect=True)
def test_unix_duplicate_forwarded_host_is_rejected(web, connection, post_headers, monkeypatch):
    def unexpected(*args):
        pytest.fail("Rejected request reached the daemon")

    monkeypatch.setattr(server, "exchange", unexpected)
    with web() as httpd, connection(httpd) as client:
        client.putrequest("POST", "/api/off", skip_host=True)
        for name, value in post_headers(httpd, **{"Content-Length": "2"}).items():
            client.putheader(name, value)
        client.putheader("X-Forwarded-Host", "other.example.test")
        client.endheaders()
        with client.getresponse() as reply:
            assert_refusal(reply, 403, SAME_ORIGIN)


@pytest.mark.parametrize("web", ["unix"], indirect=True)
def test_unix_without_forwarded_host_uses_host(web, connection, post_headers, monkeypatch):
    monkeypatch.setattr(server, "exchange", lambda *_: response({"state": None}))
    with web() as httpd, connection(httpd) as client:
        headers = post_headers(httpd, Origin="https://localhost", **{"X-Forwarded-Host": None})
        client.request("POST", "/api/off", b"{}", headers)
        with client.getresponse() as reply:
            assert reply.status == 200


@pytest.mark.parametrize("op", ["turn_on", "off", "check_in"])
def test_argumentless_commands_refuse_extra_keys(web, connection, post_headers, op):
    with web() as httpd, connection(httpd) as client:
        client.request("POST", f"/api/{op}", b'{"actor":"someone else"}', post_headers(httpd))
        with client.getresponse() as reply:
            assert reply.status == 400


def test_refusal_is_forwarded_verbatim(web, connection, post_headers, security_headers, monkeypatch):
    refusal = response({"state": {"power": False}}, "not_on", "Fireplace is off")
    monkeypatch.setattr(server, "exchange", lambda *_: refusal)
    with web() as httpd, connection(httpd) as client:
        client.request("POST", "/api/step", b'{"field":"flame","delta":-1}', post_headers(httpd))
        with client.getresponse() as reply:
            assert reply.status == 409
            assert json.load(reply) == refusal
            security_headers(reply)


@pytest.mark.parametrize(("method", "path", "body"), [("GET", "/api/state", None), ("POST", "/api/off", b"{}")])
def test_unreachable_daemon_returns_json(web, connection, post_headers, security_headers, method, path, body):
    with web() as httpd, connection(httpd) as client:
        client.request(method, path, body, post_headers(httpd))
        with client.getresponse() as reply:
            assert reply.status == 503
            assert json.load(reply)["error"]["code"] == "daemon_unavailable"
            security_headers(reply)


@pytest.mark.parametrize("bind", ["0.0.0.0", "192.0.2.1", "::", "example.test"])
@pytest.mark.parametrize("dev", [None, "test"])
def test_non_loopback_bind_rejected_at_start(tmp_path, caplog, bind, dev):
    args = ["--config", str(tmp_path / "web.toml"), "--bind", bind]
    if dev is not None:
        args.extend(["--dev-identity", dev])
    assert main(args) == 1
    assert "startup" in caplog.text
    assert "DEVELOPMENT IDENTITY ENABLED" not in caplog.text


def test_dev_identity_only_affects_identity(web, connection, post_headers, monkeypatch, caplog):
    seen = []

    def echo(path, command):
        seen.append(command)
        return response({"state": None})

    monkeypatch.setattr(server, "exchange", echo)
    with web(dev_identity="test") as httpd, connection(httpd) as client:
        client.request("GET", "/api/state")
        with client.getresponse() as reply:
            assert reply.status == 200
        headers = post_headers(httpd, **{"X-Smartfire": None, "Content-Length": "2"})
        client.request("POST", "/api/off", headers=headers)
        with client.getresponse() as reply:
            assert_refusal(reply, 403, SAME_ORIGIN)
        assert seen == [Request("get_state", "tailscale:test")]
    assert "DEVELOPMENT IDENTITY ENABLED" in caplog.text


def test_request_body_deadline(web, connection, post_headers, security_headers, monkeypatch):
    monkeypatch.setattr(server, "HTTP_TIMEOUT_S", 0.1)
    with web() as httpd, connection(httpd) as client:
        client.request("POST", "/api/off", b"{", post_headers(httpd, **{"Content-Length": "2"}))
        with client.getresponse() as reply:
            assert reply.status == 408
            security_headers(reply)


def read_event(reply):
    lines = []
    while line := reply.readline():
        if line == b"\n":
            return lines
        lines.append(line.rstrip(b"\n"))
    pytest.fail("Event stream closed")


@pytest.mark.parametrize("web", ["tcp", "unix"], indirect=True)
def test_events_emit_initial_status_changes_and_heartbeats(
    web, connection, post_headers, security_headers, monkeypatch
):
    monkeypatch.setattr(server, "EVENT_POLL_S", 0.01)
    monkeypatch.setattr(server, "HEARTBEAT_S", 0.08)
    status = {"state": {"power": False}, "age_s": 0}

    def poll(path, command):
        assert command == Request("get_state", f"tailscale:{LOGIN}")
        return response(dict(status))

    monkeypatch.setattr(server, "exchange", poll)
    with web() as httpd, connection(httpd) as client:
        client.request("GET", "/api/events", headers=post_headers(httpd))
        with client.getresponse() as reply:
            assert reply.status == 200
            assert reply.headers.get_content_type() == "text/event-stream"
            security_headers(reply)
            initial = read_event(reply)
            assert initial[0] == b"event: status"
            assert json.loads(initial[1][6:])["state"] == {"power": False}
            assert read_event(reply) == [b": heartbeat"]
            status["age_s"] = 1
            age = read_event(reply)
            assert age[0] == b"event: status"
            assert json.loads(age[1][6:])["age_s"] == 1
            status["state"] = {"power": True}
            changed = read_event(reply)
            assert changed[0] == b"event: status"
            assert json.loads(changed[1][6:])["state"] == {"power": True}


def test_sixteen_event_streams_leave_capacity_for_state_polling(web, connection, monkeypatch):
    monkeypatch.setattr(server, "exchange", lambda *_: response({"state": None}))
    with web() as httpd, ExitStack() as streams, connection(httpd) as client:
        for _ in range(16):
            listener = streams.enter_context(connection(httpd))
            listener.request("GET", "/api/events", headers={"Tailscale-User-Login": LOGIN})
            reply = streams.enter_context(listener.getresponse())
            assert reply.status == 200
            assert read_event(reply)[0] == b"event: status"
        client.request("GET", "/api/events", headers={"Tailscale-User-Login": LOGIN})
        with client.getresponse() as reply:
            assert reply.status == 503
            assert json.load(reply)["error"]["code"] == "events_busy"
        client.request("GET", "/api/state", headers={"Tailscale-User-Login": LOGIN})
        with client.getresponse() as reply:
            assert reply.status == 200
            assert json.load(reply)["status"] == {"state": None}


def test_loopback_server_does_not_resolve_dns(web, monkeypatch):
    def resolve(*args):
        pytest.fail("The server attempted to resolve its loopback address")

    monkeypatch.setattr(server.socket, "getfqdn", resolve)
    with web() as httpd:
        assert httpd.server_name == "127.0.0.1"

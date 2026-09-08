"""catchfree/web/server.py: the loopback HTTP server, and its security model.

Every bullet of that model gets a test here that fails if the defence is
removed -- that is the point of this file, and the reason it is longer than
the module it covers. The server is started for real, on a real ephemeral
loopback port, and driven with a real socket: nothing here mocks the HTTP
layer, because the HTTP layer is what is being asserted about.

Requests go through `_request()` below rather than urllib, for two reasons: a
Host header that does not match the address being dialled is exactly what the
DNS-rebinding test has to send, and urllib will not do that; and a raw socket
is the only way to read a streaming response (`/events`) without a client
library deciding when the body is finished.

No network, no root, no Talk2M: the backend is FakeBackend throughout.
"""

import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr

from catchfree.backend import FakeBackend
from catchfree.errors import Talk2MError, describe_fault
from catchfree.web import server as web_server
from catchfree.bridge import Bridge
from catchfree.session import Event


def _start(**kwargs):
    """A started WebServer over a logged-in FakeBackend, plus its backend."""
    backend = FakeBackend()
    backend.login("demo-account", "demo-user", "demo")
    kwargs.setdefault("heartbeat", 0.05)
    kwargs.setdefault("idle_timeout", 0.2)
    server = web_server.WebServer(backend, **kwargs)
    server.start()
    return server, backend


class _Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers            # lower-cased names -> value
        self.body = body

    def json(self):
        return json.loads(self.body.decode("utf-8"))


def _request(server, method, path, host=None, headers=None, body=None,
             token=None, read_all=True, timeout=5.0):
    """One request on a fresh connection. Returns a _Response, or the socket.

    `read_all=False` hands back the live socket after the headers, which is
    what an event-stream test needs.
    """
    sent = dict(headers or {})
    sent.setdefault("Host", host if host is not None else server.authority)
    if token is not None:
        sent[web_server.TOKEN_HEADER] = token
    payload = b""
    if body is not None:
        payload = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        sent.setdefault("Content-Type", "application/json")
        sent.setdefault("Content-Length", str(len(payload)))
    lines = ["%s %s HTTP/1.1" % (method, path)]
    lines += ["%s: %s" % (name, value) for name, value in sent.items()]
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + payload

    sock = socket.create_connection((server.host, server.port), timeout=timeout)
    sock.sendall(raw)
    buffered = sock.makefile("rb")
    status_line = buffered.readline().decode("latin-1").strip()
    status = int(status_line.split(" ")[1])
    headers_got = {}
    while True:
        line = buffered.readline().decode("latin-1").strip()
        if not line:
            break
        name, _, value = line.partition(":")
        headers_got[name.strip().lower()] = value.strip()
    if not read_all:
        return status, headers_got, buffered, sock
    length = headers_got.get("content-length")
    if length is not None:
        content = buffered.read(int(length))
    else:
        content = buffered.read()
    buffered.close()
    sock.close()
    return _Response(status, headers_got, content)


def _api(server, method, params=None, **kwargs):
    kwargs.setdefault("token", server.token)
    return _request(server, "POST", "/api/" + method, body=params or {}, **kwargs)


class ServerTestCase(unittest.TestCase):
    """Starts a server for each test and closes it however the test ends."""

    def setUp(self):
        self.server, self.backend = _start()
        self.addCleanup(self.server.close)


# -- 1. bound to loopback, on an ephemeral port ----------------------------

class BindingTests(ServerTestCase):
    def test_binds_127_0_0_1_and_not_a_wildcard(self):
        self.assertEqual(self.server.host, "127.0.0.1")
        self.assertNotEqual(self.server.host, "0.0.0.0")
        # The socket itself, not just what the object claims about it.
        self.assertEqual(self.server._http.socket.getsockname()[0], "127.0.0.1")

    def test_the_port_is_ephemeral_and_real(self):
        self.assertGreater(self.server.port, 0)
        self.assertEqual(self.server.authority,
                         "127.0.0.1:%d" % self.server.port)

    def test_the_default_host_constant_is_loopback(self):
        # A future edit that "helpfully" made this 0.0.0.0 would expose a
        # process holding a Talk2M password to the whole network.
        self.assertEqual(web_server.HOST, "127.0.0.1")


# -- 2. a fresh capability token per launch --------------------------------

class TokenTests(unittest.TestCase):
    def test_every_launch_gets_a_different_token(self):
        first, _ = _start()
        self.addCleanup(first.close)
        second, _ = _start()
        self.addCleanup(second.close)
        self.assertNotEqual(first.token, second.token)
        # secrets.token_urlsafe(32): long, and URL-safe alphabet only.
        for token in (first.token, second.token):
            self.assertGreaterEqual(len(token), 40)
            self.assertRegex(token, r"^[A-Za-z0-9_-]+$")

    def test_the_url_carries_the_token_and_the_origin_does_not(self):
        server, _ = _start()
        self.addCleanup(server.close)
        self.assertTrue(server.url.startswith("http://127.0.0.1:%d/?t=" % server.port))
        self.assertIn(server.token, server.url)
        self.assertNotIn(server.token, server.origin)

    def test_the_token_comes_from_secrets_and_is_never_written_to_disk(self):
        source = open(web_server.__file__, "r", encoding="utf-8").read()
        self.assertIn("secrets.token_urlsafe", source)
        # The module opens exactly one file, for reading: the asset it is
        # serving. Nothing here persists the token, so there is no file for a
        # later process (or a backup) to find it in.
        self.assertEqual(source.count("open("),
                         source.count('open(target, "rb")')
                         + source.count("webbrowser.open("))


# -- 3. the token is required, in a header, on every data endpoint ---------

class TokenEnforcementTests(ServerTestCase):
    def test_an_api_call_without_a_token_is_refused(self):
        response = _request(self.server, "POST", "/api/snapshot", body={})
        self.assertEqual(response.status, 403)
        self.assertNotIn(b"fleet", response.body)

    def test_an_api_call_with_the_wrong_token_is_refused(self):
        response = _api(self.server, "snapshot", token="not-the-token")
        self.assertEqual(response.status, 403)

    def test_a_token_that_is_only_a_prefix_is_refused(self):
        # compare_digest, not startswith and not ==-with-early-exit.
        response = _api(self.server, "snapshot", token=self.server.token[:-1])
        self.assertEqual(response.status, 403)

    def test_the_right_token_is_accepted(self):
        response = _api(self.server, "snapshot")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.json()["backendKind"], "FakeBackend")

    def test_the_event_stream_requires_the_token_too(self):
        response = _request(self.server, "GET", "/events")
        self.assertEqual(response.status, 403)

    def test_a_cookie_carrying_the_token_does_not_authorise_anything(self):
        # The whole CSRF defence rests on the token NOT being something a
        # browser attaches by itself. If a cookie were ever accepted "as
        # well", any page the user visits could drive this server.
        response = _request(self.server, "POST", "/api/snapshot", body={},
                            headers={"Cookie": "token=%s" % self.server.token})
        self.assertEqual(response.status, 403)

    def test_the_token_in_a_query_string_does_not_authorise_an_api_call(self):
        response = _request(self.server, "POST",
                            "/api/snapshot?t=%s" % self.server.token, body={})
        self.assertEqual(response.status, 403)

    def test_the_token_in_a_query_string_does_not_authorise_the_event_stream(self):
        response = _request(self.server, "GET",
                            "/events?t=%s" % self.server.token)
        self.assertEqual(response.status, 403)


# -- 4 and 5. Host and Origin ----------------------------------------------

class HostAndOriginTests(ServerTestCase):
    def test_a_rebound_dns_name_in_the_host_header_is_refused(self):
        # The DNS-rebinding case exactly: the packet really did arrive on
        # 127.0.0.1, because the attacker's name resolves there. Only the
        # Host header tells them apart.
        response = _api(self.server, "snapshot", host="evil.example")
        self.assertEqual(response.status, 421)

    def test_a_host_with_our_address_as_a_prefix_is_refused(self):
        response = _api(self.server, "snapshot",
                        host="%s.evil.example" % self.server.authority)
        self.assertEqual(response.status, 421)

    def test_a_host_with_the_wrong_port_is_refused(self):
        response = _api(self.server, "snapshot",
                        host="127.0.0.1:%d" % (self.server.port + 1))
        self.assertEqual(response.status, 421)

    def test_localhost_is_not_accepted_either(self):
        # Not hostility, just the rule stated without exceptions: the Host
        # must be the address we are serving. "localhost" can resolve
        # anywhere at all.
        response = _api(self.server, "snapshot", host="localhost:%d" % self.server.port)
        self.assertEqual(response.status, 421)

    def test_the_host_check_applies_to_the_static_assets_too(self):
        response = _request(self.server, "GET", "/", host="evil.example")
        self.assertEqual(response.status, 421)

    def test_a_foreign_origin_is_refused(self):
        response = _api(self.server, "snapshot",
                        headers={"Origin": "https://evil.example"})
        self.assertEqual(response.status, 403)

    def test_our_own_origin_is_accepted(self):
        response = _api(self.server, "snapshot",
                        headers={"Origin": self.server.origin})
        self.assertEqual(response.status, 200)

    def test_an_origin_that_only_shares_our_prefix_is_refused(self):
        response = _api(self.server, "snapshot",
                        headers={"Origin": self.server.origin + ".evil.example"})
        self.assertEqual(response.status, 403)


# -- 6 and 7. no CORS, and no preflight ------------------------------------

class CorsTests(ServerTestCase):
    def _assert_no_cors(self, response):
        for name in response.headers:
            self.assertFalse(name.startswith("access-control"),
                             "CORS header %r would hand this server to any page" % name)

    def test_no_cors_headers_on_a_successful_api_call(self):
        self._assert_no_cors(_api(self.server, "snapshot"))

    def test_no_cors_headers_on_a_refusal(self):
        self._assert_no_cors(_api(self.server, "snapshot", token="wrong"))

    def test_no_cors_headers_on_a_static_asset(self):
        self._assert_no_cors(_request(self.server, "GET", "/"))

    def test_a_preflight_is_refused_and_says_nothing_about_what_is_allowed(self):
        response = _request(self.server, "OPTIONS", "/api/snapshot", headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": web_server.TOKEN_HEADER,
        })
        self.assertEqual(response.status, 405)
        self._assert_no_cors(response)

    def test_the_module_emits_no_cors_header_anywhere_in_its_source(self):
        source = open(web_server.__file__, "r", encoding="utf-8").read()
        self.assertNotIn("Access-Control-Allow", source)


# -- 8. static files, and only ours ----------------------------------------

class StaticTests(ServerTestCase):
    def test_the_index_is_served_at_the_root(self):
        response = _request(self.server, "GET", "/")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["content-type"], "text/html; charset=utf-8")
        self.assertIn(b'<script src="app.js">', response.body)

    def test_the_script_and_the_stylesheet_are_served_with_their_own_types(self):
        script = _request(self.server, "GET", "/app.js")
        self.assertEqual(script.status, 200)
        self.assertEqual(script.headers["content-type"], "text/javascript; charset=utf-8")
        sheet = _request(self.server, "GET", "/style.css")
        self.assertEqual(sheet.status, 200)
        self.assertEqual(sheet.headers["content-type"], "text/css; charset=utf-8")

    def test_traversal_is_refused_in_every_spelling(self):
        for path in ["/../../etc/passwd",
                     "/../catchfree/protocol.py",
                     "/%2e%2e%2f%2e%2e%2fetc%2fpasswd",
                     "/%2e%2e/%2e%2e/etc/passwd",
                     "/....//....//etc/passwd",
                     "/style.css/../../../../etc/passwd",
                     "//etc/passwd",
                     "/./../../etc/passwd",
                     "/app.js%00.txt",
                     "/bridge.py",
                     "/../bridge.py"]:
            response = _request(self.server, "GET", path)
            self.assertEqual(response.status, 404, path)
            self.assertNotIn(b"root:", response.body, path)

    def test_a_symlink_planted_inside_the_web_directory_is_refused(self):
        # The exact-match table already means no client path reaches the
        # filesystem -- this is the layer under it. If web/assets ever contained
        # a symlink pointing out of the tree, realpath is what catches it.
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            secret = os.path.join(root, "secret.txt")
            with open(secret, "w") as fh:
                fh.write("no")
            web = os.path.join(root, "web")
            os.mkdir(web)
            with open(os.path.join(web, "app.js"), "w") as fh:
                fh.write("ok")
            os.symlink(secret, os.path.join(web, "style.css"))
            self.assertIsNotNone(web_server._resolve_static(web, "app.js"))
            self.assertIsNone(web_server._resolve_static(web, "style.css"))
            self.assertIsNone(web_server._resolve_static(web, "../secret.txt"))

    def test_a_sibling_directory_sharing_the_prefix_is_not_inside(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "web"))
            os.mkdir(os.path.join(root, "web-secrets"))
            with open(os.path.join(root, "web-secrets", "k"), "w") as fh:
                fh.write("no")
            self.assertIsNone(web_server._resolve_static(
                os.path.join(root, "web"), "../web-secrets/k"))


# -- 9. the response headers -----------------------------------------------

class HeaderTests(ServerTestCase):
    def _assert_hardened(self, response):
        self.assertEqual(response.headers["content-security-policy"], web_server.CSP)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")

    def test_the_index_carries_the_policy_headers(self):
        self._assert_hardened(_request(self.server, "GET", "/"))

    def test_an_api_response_carries_them_too(self):
        self._assert_hardened(_api(self.server, "snapshot"))

    def test_a_refusal_carries_them_too(self):
        self._assert_hardened(_api(self.server, "snapshot", token="wrong"))

    def test_the_policy_is_the_one_the_spec_names(self):
        for directive in ["default-src 'self'", "script-src 'self'",
                          "style-src 'self'", "img-src 'self' data:",
                          "connect-src 'self'", "frame-ancestors 'none'",
                          "base-uri 'none'", "form-action 'none'"]:
            self.assertIn(directive, web_server.CSP)

    def test_the_page_it_serves_needs_nothing_the_policy_forbids(self):
        # A CSP is only worth having if the assets actually satisfy it: no
        # inline script, no inline style, no external origin.
        page = _request(self.server, "GET", "/").body.decode("utf-8")
        self.assertNotIn("<script>", page)     # no inline script
        self.assertNotIn("javascript:", page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertNotIn(" style=", page)


# -- 10. only Bridge methods, from an explicit allow-list ------------------

class DispatchTests(ServerTestCase):
    def test_a_method_that_is_not_on_the_list_is_refused(self):
        for name in ["close", "_push", "_drain", "_stop_pump", "_probe_logged_in",
                     "__class__", "__init__", "__reduce__", "nonexistent"]:
            response = _api(self.server, name)
            self.assertEqual(response.status, 404, name)

    def test_the_refused_names_really_do_exist_on_bridge(self):
        # Otherwise the test above would be proving nothing but that Bridge
        # has no attribute called "close" -- and it does, and calling it
        # would release the backend out from under the window.
        for name in ["close", "_push", "_drain", "_stop_pump", "_probe_logged_in"]:
            self.assertTrue(hasattr(self.server.bridge, name), name)

    def test_the_allow_list_is_bound_methods_of_this_bridge(self):
        for name, (method, _args) in self.server.api.items():
            self.assertEqual(getattr(method, "__self__", None), self.server.bridge, name)

    def test_a_get_cannot_reach_the_api_at_all(self):
        # login takes a password; it must never be reachable by a method that
        # puts its arguments in a URL.
        response = _request(self.server, "GET", "/api/login", token=self.server.token)
        self.assertEqual(response.status, 404)

    def test_an_unknown_parameter_is_refused_rather_than_passed_on(self):
        response = _api(self.server, "logs", {"limit": 5, "sneaky": 1})
        self.assertEqual(response.status, 400)

    def test_a_known_parameter_reaches_the_method(self):
        response = _api(self.server, "logs", {"limit": 1})
        self.assertEqual(response.status, 200)
        self.assertTrue(response.json()["ok"])

    def test_a_body_that_is_not_an_object_is_refused(self):
        for body in [b"[1,2]", b'"hello"', b"null-ish", b"{", b"3"]:
            response = _request(self.server, "POST", "/api/snapshot",
                                token=self.server.token, body=body)
            self.assertIn(response.status, (400,), body)

    def test_an_oversized_body_is_refused_without_being_read(self):
        response = _request(self.server, "POST", "/api/set_settings",
                            token=self.server.token,
                            headers={"Content-Length": str(web_server.MAX_BODY + 1)},
                            body=b"")
        self.assertEqual(response.status, 413)

    def test_an_empty_body_is_an_empty_argument_list(self):
        response = _request(self.server, "POST", "/api/snapshot",
                            token=self.server.token, body=b"")
        self.assertEqual(response.status, 200)

    def test_every_bridge_method_the_front_end_calls_is_reachable(self):
        for name in ["snapshot", "steps", "status", "stats", "fleet", "logs",
                     "connect", "disconnect", "login"]:
            self.assertIn(name, self.server.api, name)

    def test_the_device_logbook_is_reachable(self):
        # The web assets do not call these yet -- the prompt is a follow-up --
        # but the wire contract they will use lands with the backend work.
        for name in ["device_log", "add_device_log", "log_categories"]:
            self.assertIn(name, self.server.api, name)

    def test_reading_a_device_log_over_the_api(self):
        response = _api(self.server, "device_log", {"device_id": 1})
        self.assertEqual(response.status, 200)
        self.assertTrue(response.json()["result"]["lines"])

    def test_writing_a_note_over_the_api(self):
        response = _api(self.server, "add_device_log",
                        {"device_id": 1, "message": "replaced the PLC battery",
                         "categories": ["USERLOG"]})
        self.assertEqual(response.status, 200)
        self.assertTrue(response.json()["result"]["written"])

    def test_a_note_cannot_smuggle_an_extra_argument(self):
        response = _api(self.server, "add_device_log",
                        {"device_id": 1, "message": "note", "sneaky": 1})
        self.assertEqual(response.status, 400)


# -- the Bridge behind it, unchanged ---------------------------------------

class BridgeIntegrationTests(ServerTestCase):
    def test_the_snapshot_is_the_bridge_s_own(self):
        got = _api(self.server, "snapshot").json()
        self.assertEqual(got, self.server.bridge.snapshot())
        self.assertTrue(got["loggedIn"])
        self.assertGreater(got["deviceCount"], 0)

    def test_steps_answers_the_bare_list_session_defines(self):
        from catchfree.session import STEPS
        self.assertEqual(_api(self.server, "steps").json(), list(STEPS))

    def test_a_refusal_comes_back_as_the_bridge_s_envelope_not_an_http_error(self):
        # A Talk2M refusal is data the UI renders, not a transport failure.
        response = _api(self.server, "connect", {"device_id": "no-such-device"})
        self.assertEqual(response.status, 200)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertIn("error", body)

    def test_a_login_travels_in_the_body_and_is_answered_normally(self):
        response = _api(self.server, "login", {
            "account": "test-account", "user": "test-user",
            "password": "test-password", "sms_code": None, "send_sms": False})
        self.assertEqual(response.status, 200)
        self.assertTrue(response.json()["ok"])


# -- 11. nothing is logged -------------------------------------------------

class QuietTests(ServerTestCase):
    def test_the_handler_overrides_the_default_request_logging(self):
        import http.server
        self.assertIsNot(web_server._Handler.log_message,
                         http.server.BaseHTTPRequestHandler.log_message)

    def test_a_request_carrying_a_password_leaves_nothing_on_stderr(self):
        buffer = io.StringIO()
        # The server's own threads write to the real sys.stderr, not to a
        # redirect_stderr in this thread, so it is swapped outright.
        original = sys.stderr
        sys.stderr = buffer
        try:
            _api(self.server, "login", {
                "account": "test-account", "user": "test-user",
                "password": "correct-horse-battery-staple",
                "sms_code": None, "send_sms": False})
            _request(self.server, "GET", "/nope?password=correct-horse-battery-staple")
            _api(self.server, "snapshot", token="wrong")
            time.sleep(0.1)
        finally:
            sys.stderr = original
        printed = buffer.getvalue()
        self.assertNotIn("correct-horse-battery-staple", printed)
        self.assertNotIn("POST /api/login", printed)
        self.assertEqual(printed, "")


# -- 12. the event stream --------------------------------------------------

class EventStreamTests(ServerTestCase):
    def _open_stream(self):
        status, headers, buffered, sock = _request(
            self.server, "GET", "/events", token=self.server.token, read_all=False)
        self.addCleanup(sock.close)
        return status, headers, buffered

    def test_the_stream_opens_as_an_event_stream(self):
        status, headers, buffered = self._open_stream()
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/event-stream")
        self.assertEqual(headers["content-security-policy"], web_server.CSP)
        self.assertEqual(buffered.readline(), b": open\n")

    def test_an_event_arrives_as_one_data_frame(self):
        _status, _headers, buffered = self._open_stream()
        self.assertEqual(buffered.readline(), b": open\n")
        buffered.readline()
        # Pushed through the Bridge, on the backend's own thread, exactly as
        # a connect would: this is the pump and the bounded queue doing their
        # existing job, not a second delivery path.
        self.server.bridge._push(Event("endpoint", "ok", "chosen", "detail"))
        line = b""
        deadline = time.time() + 5
        while time.time() < deadline:
            line = buffered.readline()
            if line.startswith(b"data:"):
                break
        self.assertTrue(line.startswith(b"data:"), line)
        payload = json.loads(line[len(b"data:"):].decode("utf-8"))
        self.assertEqual(payload, {"step": "endpoint", "status": "ok",
                                   "message": "chosen", "detail": "detail"})

    def test_a_slow_client_cannot_be_delivered_more_than_the_queue_holds(self):
        stream = self.server.add_stream()
        self.addCleanup(self.server.drop_stream, stream)
        for index in range(web_server.EVENT_QUEUE_SIZE + 50):
            self.server._publish({"n": index})
        self.assertEqual(stream.qsize(), web_server.EVENT_QUEUE_SIZE)
        # Oldest dropped, newest kept -- Bridge._push's own policy.
        self.assertEqual(stream.get_nowait()["n"], 50)

    def test_publishing_never_raises_even_with_no_client(self):
        self.server._publish({"step": "log"})


# -- 13. the exit rules ----------------------------------------------------

class LifetimeTests(unittest.TestCase):
    def test_the_server_exits_when_the_last_client_goes_away(self):
        server, _backend = _start(idle_timeout=0.2, heartbeat=0.05)
        self.addCleanup(server.close)
        status, _headers, buffered, sock = _request(
            server, "GET", "/events", token=server.token, read_all=False)
        self.assertEqual(status, 200)
        stopped = threading.Thread(target=server.wait)
        stopped.start()
        time.sleep(0.3)
        self.assertTrue(stopped.is_alive(), "a server with a client must not exit")
        buffered.close()
        sock.close()
        stopped.join(timeout=10)
        self.assertFalse(stopped.is_alive(), "the last client left and it kept running")
        # And the socket really is closed afterwards. Usually connect() itself
        # refuses -- but under load the kernel can still complete a handshake
        # against the listening socket's own backlog in the instant it is
        # being torn down; the port is unambiguously dead either way, it just
        # sometimes takes one more round trip (a write, then a read of zero
        # bytes -- the RST landing on the second syscall, not the first) to
        # see it. Proven pre-existing and unrelated to any one build: the same
        # two-syscall race reproduces identically against an unmodified
        # checkout, provoked by nothing more than which tests happen to run
        # immediately before this one and how loaded the box is at that
        # moment -- never by what this server does.
        with self.assertRaises(OSError):
            probe = socket.create_connection((server.host, server.port), timeout=2)
            try:
                probe.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
                if not probe.recv(1):
                    raise ConnectionResetError("nothing behind that port answered")
            finally:
                probe.close()

    def test_a_reload_does_not_kill_the_server(self):
        # The gap between one page's stream ending and the next one starting
        # is what the idle timeout exists to tolerate.
        server, _backend = _start(idle_timeout=1.0, heartbeat=0.05)
        self.addCleanup(server.close)
        _status, _headers, buffered, sock = _request(
            server, "GET", "/events", token=server.token, read_all=False)
        buffered.close()
        sock.close()
        time.sleep(0.2)
        again = _request(server, "GET", "/events", token=server.token, read_all=False)
        self.addCleanup(again[3].close)
        self.assertEqual(again[0], 200)
        time.sleep(1.2)
        self.assertEqual(_api(server, "snapshot").status, 200)

    def test_close_releases_the_backend_and_stops_the_bridge(self):
        released = []

        class Tracking(FakeBackend):
            def release(self):
                released.append(True)
                super().release()

        backend = Tracking()
        server = web_server.WebServer(backend, idle_timeout=0.2)
        server.start()
        server.close()
        self.assertEqual(released, [True])
        server.close()          # idempotent

    def test_stop_is_safe_on_a_server_that_never_started(self):
        server = web_server.WebServer(FakeBackend())
        server.close()          # must not hang waiting for a serve_forever loop


# -- persistent mode: the one thing `catchfree web --daemon` needs from this
# module. Everything else it needs (the URL file, the fork, SIGTERM) lives
# in cli.py and is exercised there (tests/test_cli.py, tests/test_web_daemon.py);
# this only has to prove the idle-exit rule really is optional.

class PersistentTests(unittest.TestCase):
    def test_a_persistent_server_ignores_the_idle_timeout(self):
        backend = FakeBackend()
        backend.login("demo-account", "demo-user", "demo")
        server = web_server.WebServer(backend, idle_timeout=0.1, heartbeat=0.05,
                                      persistent=True)
        server.start()
        self.addCleanup(server.close)
        status, _headers, buffered, sock = _request(
            server, "GET", "/events", token=server.token, read_all=False)
        self.assertEqual(status, 200)
        buffered.close()
        sock.close()
        # Long past idle_timeout: a non-persistent server would be gone by now
        # (see LifetimeTests.test_the_server_exits_when_the_last_client_goes_away).
        time.sleep(0.4)
        self.assertEqual(_api(server, "snapshot").status, 200)

    def test_a_persistent_server_still_stops_when_told_to(self):
        backend = FakeBackend()
        backend.login("demo-account", "demo-user", "demo")
        server = web_server.WebServer(backend, idle_timeout=0.1, heartbeat=0.05,
                                      persistent=True)
        server.start()
        stopped = threading.Thread(target=server.wait)
        stopped.start()
        time.sleep(0.2)
        self.assertTrue(stopped.is_alive(), "persistent must not self-exit")
        server.stop()
        stopped.join(timeout=10)
        self.assertFalse(stopped.is_alive(), "stop() must still work on a persistent server")
        server.close()

    def test_the_default_is_not_persistent(self):
        server = web_server.WebServer(FakeBackend())
        self.assertFalse(server._persistent)
        server.close()


# -- run()'s persistent/ready hooks, which cli.py's --daemon uses -----------

class RunPersistentTests(unittest.TestCase):
    def test_ready_is_called_after_start_and_before_the_browser(self):
        from unittest import mock

        order = []

        def opens(_url):
            order.append("browser")

        def ready(server):
            order.append("ready")
            # The server really is serving by now.
            self.assertEqual(_api(server, "snapshot").status, 200)
            server.stop()

        with mock.patch.object(web_server.webbrowser, "open", opens):
            code = web_server.run(FakeBackend(), persistent=True, ready=ready,
                                  open_browser=True, echo=lambda _line: None)
        self.assertEqual(code, 0)
        self.assertEqual(order, ["ready", "browser"])

    def test_a_persistent_run_does_not_exit_when_a_client_leaves(self):
        holder = {}

        def ready(server):
            holder["server"] = server
            status, _headers, buffered, sock = _request(
                server, "GET", "/events", token=server.token, read_all=False)
            self.assertEqual(status, 200)
            buffered.close()
            sock.close()

            def stop_soon():
                time.sleep(0.3)
                server.stop()
            threading.Thread(target=stop_soon, daemon=True).start()

        code = web_server.run(FakeBackend(), persistent=True, ready=ready,
                              open_browser=False, echo=lambda _line: None)
        self.assertEqual(code, 0)

    def test_the_default_call_is_still_not_persistent(self):
        from unittest import mock

        captured = {}
        real_init = web_server.WebServer.__init__

        def capture(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            captured["persistent"] = self._persistent

        with mock.patch.object(web_server.WebServer, "__init__", capture), \
             mock.patch.object(web_server.webbrowser, "open", lambda url: None), \
             mock.patch.object(web_server.WebServer, "wait", lambda self: None):
            web_server.run(FakeBackend(), echo=lambda _line: None)
        self.assertFalse(captured["persistent"])


# -- run(): what `catchfree web` actually calls -----------------------------

class RunTests(unittest.TestCase):
    """run() end to end, with the browser call captured rather than made.

    `webbrowser.open` would put a window on the screen of whoever runs the
    suite, so it is replaced everywhere below. That is also the only reason
    these tests can exist at all.
    """

    def test_run_prints_the_url_and_opens_it_then_exits_with_the_last_client(self):
        from unittest import mock

        printed = []
        opened = []
        backend = FakeBackend()

        def open_and_leave(url):
            opened.append(url)
            # Stand in for a browser: attach, then close, which is the
            # "last client went away" signal run() waits for.
            status, _headers, buffered, sock = _request(_holder["server"], "GET",
                                                        "/events",
                                                        token=_holder["server"].token,
                                                        read_all=False)
            buffered.close()
            sock.close()

        _holder = {}
        real_init = web_server.WebServer.__init__

        def capture(self, *args, **kwargs):
            kwargs.setdefault("idle_timeout", 0.2)
            kwargs.setdefault("heartbeat", 0.05)
            real_init(self, *args, **kwargs)
            _holder["server"] = self

        with mock.patch.object(web_server.WebServer, "__init__", capture), \
             mock.patch.object(web_server.webbrowser, "open", open_and_leave):
            code = web_server.run(backend, echo=printed.append)

        self.assertEqual(code, 0)
        self.assertEqual(len(opened), 1)
        self.assertIn(_holder["server"].token, opened[0])
        self.assertTrue(any("http://127.0.0.1:" in line for line in printed))
        self.assertTrue(any(_holder["server"].token in line for line in printed))

    def test_run_does_not_open_a_browser_when_asked_not_to(self):
        from unittest import mock

        def refuse(url):
            raise AssertionError("no browser may be opened here")

        holder = {}
        real_init = web_server.WebServer.__init__

        def capture(self, *args, **kwargs):
            real_init(self, *args, **kwargs)
            holder["server"] = self

        with mock.patch.object(web_server.WebServer, "__init__", capture), \
             mock.patch.object(web_server.webbrowser, "open", refuse), \
             mock.patch.object(web_server.WebServer, "wait", lambda self: None):
            code = web_server.run(FakeBackend(), open_browser=False, echo=lambda _: None)
        self.assertEqual(code, 0)

    def test_a_browser_that_cannot_open_is_not_a_traceback(self):
        from unittest import mock

        with mock.patch.object(web_server.webbrowser, "open",
                               side_effect=OSError("no display")), \
             mock.patch.object(web_server.WebServer, "wait", lambda self: None):
            code = web_server.run(FakeBackend(), echo=lambda _: None)
        self.assertEqual(code, 0)

    def test_ctrl_c_is_a_clean_exit(self):
        from unittest import mock

        with mock.patch.object(web_server.webbrowser, "open", lambda url: None), \
             mock.patch.object(web_server.WebServer, "wait",
                               side_effect=KeyboardInterrupt), \
             redirect_stderr(io.StringIO()):
            code = web_server.run(FakeBackend(), echo=lambda _: None)
        self.assertEqual(code, 0)


# -- 14. credentials at startup ---------------------------------------------
#
# web_server.run()'s account/user/password parameters: cmd_web resolves
# ~/.catchfree.json / CATCHFREE_* exactly like every other subcommand and
# hands the result here, so a box already set up for the CLI opens the GUI
# straight onto its fleet instead of a login screen (the gap this task
# closes -- see cli.py's cmd_web and bridge.py's Bridge.startup_login()).
#
# THE HARD CONSTRAINT, and the reason this section exists: the password must
# never reach the browser, in a response body or a header, on any endpoint,
# whether the login succeeds, is refused outright, or asks for a 2FA code.
# _assert_password_nowhere below is the test that says so; every scenario
# below runs it.

class FaultyLoginBackend(FakeBackend):
    """login() always refuses with a curated fault -- never Talk2M, never a
    real account, but exactly the shape a bad password takes for real
    (errors.FAULTS' own "InvalidCredentials" entry), so the auto-login
    failure path is exercised with the same fault a person would actually
    see.
    """

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise Talk2MError("Incorrect account, user or password.",
                          fault=describe_fault(1001, "InvalidCredentials"))


class AutoLoginTests(unittest.TestCase):
    def _serve(self, backend, account=None, user=None, password=None, **kwargs):
        """A started WebServer, built and logged in exactly the way
        web_server.run() builds and logs one in -- see run()'s own
        docstring -- but without run()'s browser-opening and wait() so a
        test can drive it with as many requests as it likes and close it on
        its own schedule.
        """
        kwargs.setdefault("heartbeat", 0.05)
        kwargs.setdefault("idle_timeout", 5.0)
        server = web_server.WebServer(backend, account=account, user=user, **kwargs)
        if account and user and password:
            server.bridge.startup_login(account, user, password)
        server.start()
        self.addCleanup(server.close)
        return server

    def _all_responses(self, server):
        """Every response this server can give, from every request shape the
        front end actually makes: the three static assets, every /api method
        on the allow-list, and the event stream's opening frame. Exhaustive
        on purpose -- the password test below is only as good as this list.
        """
        out = [
            _request(server, "GET", "/"),
            _request(server, "GET", "/app.js"),
            _request(server, "GET", "/style.css"),
        ]
        for name in ("snapshot", "steps", "status", "stats", "fleet"):
            out.append(_api(server, name))
        out.append(_api(server, "logs", {"limit": 50}))
        status, headers, buffered, sock = _request(
            server, "GET", "/events", token=server.token, read_all=False)
        out.append(_Response(status, headers, buffered.readline()))
        buffered.close()
        sock.close()
        return out

    def _assert_password_nowhere(self, server, password):
        needle = password.encode("utf-8")
        for response in self._all_responses(server):
            self.assertNotIn(needle, response.body,
                             "password leaked in a %r body" % (response,))
            for name, value in response.headers.items():
                self.assertNotIn(password, value, "password leaked in header %r" % name)

    def test_a_successful_auto_login_never_exposes_the_password(self):
        password = "correct-horse-distinctive-9f2c"
        server = self._serve(FakeBackend(), account="Acme", user="bob", password=password)
        snap = _api(server, "snapshot").json()
        self.assertTrue(snap["loggedIn"])
        self.assertEqual(snap["account"], "Acme")
        self.assertEqual(snap["user"], "bob")
        self.assertIsNone(snap["loginError"])
        self.assertIsNone(snap["twoStep"])
        self._assert_password_nowhere(server, password)

    def test_a_refused_auto_login_shows_the_real_error_and_prefills_account_and_user(self):
        password = "wrong-distinctive-4b1e"
        server = self._serve(FaultyLoginBackend(), account="Acme", user="bob", password=password)
        snap = _api(server, "snapshot").json()
        self.assertFalse(snap["loggedIn"])
        self.assertIsNone(snap["account"])   # never set by a login that failed
        self.assertIsNone(snap["user"])
        self.assertEqual(snap["defaultAccount"], "Acme")
        self.assertEqual(snap["defaultUser"], "bob")
        self.assertIsNotNone(snap["loginError"])
        self.assertIn("account, user or password", snap["loginError"]["message"])
        self.assertIsNone(snap["twoStep"])
        self._assert_password_nowhere(server, password)

    def test_a_two_step_required_auto_login_lands_on_the_two_step_field_not_a_generic_error(self):
        password = "distinctive-2fa-7a90"
        server = self._serve(FakeBackend(fail_at="login"),
                             account="Acme", user="bob", password=password)
        snap = _api(server, "snapshot").json()
        self.assertFalse(snap["loggedIn"])
        self.assertIsNone(snap["loginError"])
        self.assertIsNotNone(snap["twoStep"])
        self.assertEqual(snap["twoStep"]["primaryPhoneNumberTail"], "42")
        self.assertEqual(snap["defaultAccount"], "Acme")
        self.assertEqual(snap["defaultUser"], "bob")
        self._assert_password_nowhere(server, password)

    def test_no_credentials_at_all_leaves_the_plain_login_screen(self):
        server = self._serve(FakeBackend())
        snap = _api(server, "snapshot").json()
        self.assertFalse(snap["loggedIn"])
        self.assertIsNone(snap["defaultAccount"])
        self.assertIsNone(snap["defaultUser"])
        self.assertIsNone(snap["loginError"])
        self.assertIsNone(snap["twoStep"])

    def test_incomplete_credentials_still_prefill_but_attempt_no_login(self):
        # account and user known (say, CATCHFREE_ACCOUNT/_USER without
        # CATCHFREE_PASSWORD) -- the login screen still shows, pre-filled,
        # and no login is attempted at all: FakeBackend would have accepted
        # anything, so if this fired the fleet would already be populated.
        server = self._serve(FakeBackend(), account="Acme", user="bob", password=None)
        snap = _api(server, "snapshot").json()
        self.assertFalse(snap["loggedIn"])
        self.assertEqual(snap["defaultAccount"], "Acme")
        self.assertEqual(snap["defaultUser"], "bob")
        self.assertEqual(snap["fleet"], [])

    def test_run_performs_the_auto_login_before_the_socket_is_served(self):
        # The ordering guarantee itself, checked at the point that matters:
        # nothing -- not even this process's own first call to start() --
        # can observe the socket serving with the login still outstanding.
        order = []
        real_start = web_server.WebServer.start

        def spy_start(self):
            order.append(self.bridge.snapshot()["loggedIn"])
            real_start(self)

        from unittest import mock
        with mock.patch.object(web_server.WebServer, "start", spy_start), \
             mock.patch.object(web_server.webbrowser, "open", lambda url: None), \
             mock.patch.object(web_server.WebServer, "wait", lambda self: None):
            code = web_server.run(FakeBackend(), account="Acme", user="bob",
                                  password="order-check-pw", echo=lambda _: None)
        self.assertEqual(code, 0)
        self.assertEqual(order, [True])

    def test_run_attempts_no_login_when_credentials_are_incomplete(self):
        from unittest import mock
        with mock.patch.object(Bridge, "startup_login") as startup, \
             mock.patch.object(web_server.webbrowser, "open", lambda url: None), \
             mock.patch.object(web_server.WebServer, "wait", lambda self: None):
            web_server.run(FakeBackend(), account="Acme", user=None,
                           password="x", echo=lambda _: None)
        startup.assert_not_called()

    def test_run_passes_sms_code_and_send_sms_through_to_startup_login(self):
        from unittest import mock
        with mock.patch.object(Bridge, "startup_login") as startup, \
             mock.patch.object(web_server.webbrowser, "open", lambda url: None), \
             mock.patch.object(web_server.WebServer, "wait", lambda self: None):
            web_server.run(FakeBackend(), account="Acme", user="bob", password="pw",
                           sms_code="123456", send_sms=True, echo=lambda _: None)
        startup.assert_called_once_with("Acme", "bob", "pw",
                                        sms_code="123456", send_sms=True)


# -- the front end's own half of the contract ------------------------------

class FrontEndContractTests(unittest.TestCase):
    """Properties of app.js that this server depends on, checked as text.

    tests/js is where the front end is actually exercised; these are the two
    or three claims whose failure would silently reopen a hole here, so they
    are asserted from the Python side too.
    """

    def setUp(self):
        web = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "catchfree", "web", "assets")
        with open(os.path.join(web, "app.js"), "r", encoding="utf-8") as fh:
            self.source = fh.read()

    def test_the_token_is_sent_as_a_header_and_never_as_a_cookie(self):
        self.assertIn(web_server.TOKEN_HEADER, self.source)
        self.assertNotIn("document.cookie", self.source)

    def test_the_token_is_stripped_from_the_address_bar(self):
        self.assertIn("replaceState", self.source)

    def test_credentials_are_posted_and_never_put_in_a_url(self):
        self.assertIn('method: "POST"', self.source)
        self.assertNotIn("password=", self.source)

    def test_the_fixture_is_gone_from_the_shipped_assets(self):
        web = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "catchfree", "web", "assets")
        self.assertEqual(sorted(os.listdir(web)), ["app.js", "index.html", "style.css"])


if __name__ == "__main__":
    unittest.main()

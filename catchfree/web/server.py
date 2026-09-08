"""The web UI's front door: a loopback HTTP server the user's own browser drives.

Replaces the pywebview shell. `Bridge` (catchfree/bridge.py, one level up and
shared with any other front end) is unchanged and still holds every decision
the GUI makes; this module only gives it a wire.

    GET  /                   -> index.html
    GET  /style.css, /app.js -> the three files in web/assets, and nothing else
    POST /api/<method>       -> one allow-listed Bridge method, JSON in, JSON out
    GET  /events             -> text/event-stream, the Bridge's event queue

Stdlib only, like everything else in catchfree: `http.server` ships with
Python, so the web UI stops being the one part of this project that needs a
third-party package, a venv and a system WebKit runtime to start.

What this costs, and it is the only serious cost: the bridge acquires a
network surface it did not have. `js_api` was an in-process call; a socket is
reachable by every process on the machine and, without care, by any web page
the user visits -- and this process holds a Talk2M password and can command a
daemon that opens VPN tunnels to industrial machinery. The defences are
listed once here and each has a test that fails if it is removed
(tests/test_web_server.py):

  1. Bound to 127.0.0.1 explicitly, on an ephemeral port. Never 0.0.0.0,
     never a hostname that might resolve outward.
  2. A capability token per launch, from secrets.token_urlsafe, generated
     fresh on every start and never written to disk. The browser is opened at
     `.../?t=<token>`; app.js reads it once and removes it from the address
     bar.
  3. Every /api and /events request carries that token in a REQUEST HEADER
     (TOKEN_HEADER), never a cookie. This is the whole CSRF defence: a
     cross-origin page cannot read the token, and cannot set a custom header
     without a CORS preflight, which is refused. There is deliberately no
     second, ambient way to authenticate -- no cookie, no query string on
     /api -- because a second path is a second thing to get wrong.
  4. The Host header must be exactly the loopback address and port being
     served. That is the DNS-rebinding defence: an attacker who points
     `evil.example` at 127.0.0.1 still fails this check.
  5. An Origin header, when present, must be our own.
  6. No CORS headers are emitted at all, on any response, including refusals.
     Same-origin only, by omission.
  7. Tokens are compared with hmac.compare_digest.
  8. Only the three files in web/assets are served, and only through an exact
     table lookup on the unquoted request path (STATIC) -- no client-supplied
     path ever reaches the filesystem layer -- with the result realpath'd and
     confirmed inside web/assets anyway (_resolve_static), which is what
     catches a symlink planted inside that directory.
  9. CSP, X-Content-Type-Options and Referrer-Policy on every response.
 10. The server exits when the last client goes away, and on Ctrl-C. A
     forgotten tab must not leave a credential-holding server running for
     days.
 11. Credentials arrive in POST bodies only, and log_message is overridden to
     silence BaseHTTPRequestHandler's default request logging -- see its own
     docstring: that default prints the request line to stderr, and this
     process is the one that handles a password.

What is explicitly NOT claimed: none of this protects against a hostile local
process running as the same user. Such a process can read the token off the
browser's command line, or simply read ~/.catchfree.json. That is the trust
boundary the CLI has always had and it is not made worse here.
"""

import hmac
import http.server
import json
import os
import queue
import secrets
import select
import socket
import threading
import time
import urllib.parse
import webbrowser

from ..bridge import Bridge

# Resolved once, at import, and realpath'd here rather than at every request:
# this is the root every served file is checked against, so it must be the
# resolved form or the comparison in _resolve_static compares a symlinked
# root against a resolved target and rejects everything.
ASSETS = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets"))

HOST = "127.0.0.1"

# Custom, and that is the point: a cross-origin page cannot set it without a
# CORS preflight, and the preflight is refused (see do_OPTIONS). A header a
# browser would send by itself -- a cookie, basic auth -- would be ambient
# authority any page could ride.
TOKEN_HEADER = "X-Catchfree-Token"
# Where the token is allowed to appear ONCE: the initial navigation, which is
# how the browser gets it at all. app.js strips it from the address bar
# immediately (history.replaceState) and keeps it in sessionStorage, which is
# origin-scoped and unreadable to any other page.
TOKEN_QUERY = "t"

# The assets need no network at all, so this is not aspirational.
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; "
       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'none'")

# The whole served filesystem, as data. A request path is looked up here
# after unquoting and matched exactly; anything else is a 404 before any path
# arithmetic happens. The content types are explicit because nosniff is set:
# a wrong type here is a blank page, not a guess.
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}

# Big enough for any real call (a settings patch, a login), small enough that
# a body cannot be used to make this process allocate.
MAX_BODY = 64 * 1024

# Per connected browser, and matches Bridge's own _EVENT_QUEUE_SIZE for the
# same reason: generous enough that a burst of openvpn log lines never hits
# it, small enough that a client that stops reading cannot grow it forever.
EVENT_QUEUE_SIZE = 256

# How often an idle event stream writes an SSE comment, to keep a proxy or a
# NAT from timing the stream out. Not the closed-tab detector -- that is
# _client_gone(), which is immediate; a heartbeat is a poor one anyway, since
# the first write after a close succeeds and only the second fails.
HEARTBEAT = 15.0

# How long the server waits, after the last event stream ends, before exiting.
# Not zero: a page reload drops the stream and opens a new one a moment
# later, and a server that exited in that gap would make F5 fatal.
IDLE_TIMEOUT = 5.0

# How often an open event stream wakes up to check whether its browser is
# still there. Not the same thing as the heartbeat above -- see _serve_events
# -- and deliberately much shorter: this is the latency between a tab closing
# and the countdown to shutdown starting.
STREAM_POLL = 1.0

# How often serve_forever wakes to check whether it has been asked to stop.
# It is also the floor on how long stop() takes, which is why it is well under
# a second: a suite that starts and stops a server per test pays it every
# time, and a person hitting Ctrl-C notices half a second.
SERVE_POLL = 0.05

# Tells an event-stream loop to stop without waiting out its heartbeat.
_STOP = object()


def _resolve_static(root, name):
    """`name` under `root`, resolved -- or None if it does not stay inside.

    The second layer, not the first: STATIC's exact-match lookup already
    means no client-supplied path reaches here, only one of three literal file
    names this module wrote itself. What this catches is the case that
    survives that -- a symlink planted inside web/assets pointing at
    /etc/shadow, or a web/assets that is itself a symlink somewhere
    unexpected. realpath resolves both before the comparison.

    Compared with a trailing separator (`root + os.sep`), never a bare
    startswith: `/home/x/web-secrets` starts with `/home/x/web` as a string
    and is not inside it as a directory.
    """
    root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root, name))
    if target != root and not target.startswith(root + os.sep):
        return None
    if not os.path.isfile(target):
        return None
    return target


def _static_entry(path):
    """(file name, content type) for a request path, or None.

    Unquoted first, so a percent-encoded traversal (`/%2e%2e%2fetc%2fpasswd`)
    is compared in the same alphabet as a plain one -- and then matched
    against a fixed table rather than joined onto anything. That is why
    traversal is not a class of bug this server can have: there is no path
    arithmetic on client input to get wrong.
    """
    try:
        unquoted = urllib.parse.unquote(path, errors="strict")
    except (UnicodeDecodeError, ValueError):
        return None
    return STATIC.get(unquoted)


class _Handler(http.server.BaseHTTPRequestHandler):
    """One request. Every guard in the module docstring is applied here."""

    # HTTP/1.1 so a browser can keep a connection alive -- an SSE stream on a
    # 1.0 connection is closed after every write.
    protocol_version = "HTTP/1.1"
    server_version = "catchfree"
    sys_version = ""            # no Python version in the Server header

    # -- the guards

    def log_message(self, fmt, *args):
        """Silence. Deliberate, and part of the security model.

        BaseHTTPRequestHandler's default prints the request line -- method,
        path, status -- to stderr for every request. This process is the one
        that handles a Talk2M password, and the rule everywhere else in
        catchfree is that a credential never reaches a log line. A password
        arrives in a POST body and so would not appear in a request line
        today, but a future endpoint that took a query parameter would put it
        there silently, and `catchfree web` running in a terminal (or under
        systemd) would then have it in the journal.

        Overriding this one method covers log_request and log_error too --
        both funnel through it -- so send_error()'s own logging is silenced
        as well. Nothing is lost: a browser's dev tools show every request
        this could have printed, with more detail.
        """

    def _refuse(self, status, message):
        """A short, fixed refusal. Never echoes anything the client sent.

        The body is a constant per call site: a refusal that quoted the path,
        the header or the body it disliked would be a reflection point, and
        it would put client-controlled text into a page that CSP is otherwise
        keeping inert.

        The connection is closed afterwards, always. Most refusals happen
        before the request body has been read, and leaving an unread body in
        the socket on a keep-alive connection desynchronises the next
        request on it -- the first line of the body would be parsed as a
        request line. Closing costs a rare reconnect and cannot desync.
        """
        self.close_connection = True
        body = message.encode("utf-8")
        self.send_response(status)
        self._common_headers()
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _common_headers(self):
        """The headers every response carries, refusals included.

        No Access-Control-* anywhere in this file: same-origin only, by
        omission. no-store is not security but it is the fix for a real trap
        (CLAUDE.md #7): a browser that cached app.js across a restart of this
        server would serve yesterday's front end against today's Python.
        """
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _web(self):
        return self.server.web

    def _check_host(self):
        """The Host header must name the loopback socket we are actually on.

        This is the DNS-rebinding defence. An attacker who makes
        `evil.example` resolve to 127.0.0.1 gets a browser that will happily
        connect here and treat the result as same-origin with their page --
        but the request carries `Host: evil.example`, and this rejects it.
        Exact match, not a suffix or a prefix: `127.0.0.1:41234.evil.example`
        is not us either.
        """
        return self.headers.get("Host") == self._web().authority

    def _check_origin(self):
        """An Origin, if the browser sent one, must be ours.

        Absent is allowed: a same-origin GET navigation sends no Origin at
        all, and the token check is what actually authorises /api and
        /events. Present-and-foreign is refused outright -- it can only mean
        another page is trying.
        """
        origin = self.headers.get("Origin")
        return origin is None or origin == self._web().origin

    def _check_token(self):
        """The capability token, from the request header and nowhere else.

        compare_digest, not ==, so a wrong token cannot be narrowed down by
        timing one character at a time.
        """
        sent = self.headers.get(TOKEN_HEADER) or ""
        return hmac.compare_digest(sent, self._web().token)

    def _guard(self, need_token):
        """Every check that applies to this request, in order. True to proceed."""
        if not self._check_host():
            # 421 is the honest code (this request was directed at a host we
            # do not serve) and it is not one a fetch() can mistake for data.
            self._refuse(421, "wrong host")
            return False
        if not self._check_origin():
            self._refuse(403, "forbidden origin")
            return False
        if need_token and not self._check_token():
            self._refuse(403, "forbidden")
            return False
        return True

    # -- methods

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        entry = _static_entry(path)
        if entry is not None:
            # No token: these three files are inert, hold no secret, and are
            # in the repository. Requiring one here would only mean a reload
            # of a URL whose token app.js has already stripped serves
            # nothing at all.
            if not self._guard(need_token=False):
                return
            self._serve_static(entry)
            return
        if path == "/events":
            if not self._guard(need_token=True):
                return
            self._serve_events()
            return
        self._refuse(404, "not found")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/"):
            self._refuse(404, "not found")
            return
        if not self._guard(need_token=True):
            return
        self._serve_api(path[len("/api/"):])

    def do_OPTIONS(self):
        """Refused, with no CORS headers -- which is what refuses a preflight.

        A cross-origin page that wants to set TOKEN_HEADER must preflight
        first. This answers 405 and says nothing about allowed origins,
        methods or headers, so the preflight fails and the real request is
        never sent. Nothing same-origin needs OPTIONS.
        """
        self._refuse(405, "method not allowed")

    def do_HEAD(self):
        self._refuse(405, "method not allowed")

    def do_PUT(self):
        self._refuse(405, "method not allowed")

    def do_DELETE(self):
        self._refuse(405, "method not allowed")

    # -- static

    def _serve_static(self, entry):
        name, content_type = entry
        target = _resolve_static(ASSETS, name)
        if target is None:
            self._refuse(404, "not found")
            return
        try:
            with open(target, "rb") as fh:
                body = fh.read()
        except OSError:
            self._refuse(404, "not found")
            return
        self.send_response(200)
        self._common_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- the API

    def _read_body(self):
        """The POST body as a dict, or None (a refusal has already been sent).

        Bounded before it is read, not after: Content-Length is the client's
        claim about the size, and honouring an unbounded one is how a socket
        turns into a memory limit.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._refuse(400, "bad request")
            return None
        if length < 0:
            self._refuse(400, "bad request")
            return None
        if length > MAX_BODY:
            self._refuse(413, "body too large")
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            params = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            self._refuse(400, "bad request")
            return None
        if params is None:
            params = {}
        if not isinstance(params, dict):
            self._refuse(400, "bad request")
            return None
        return params

    def _serve_api(self, name):
        entry = self._web().api.get(name)
        if entry is None:
            # An unknown -- or deliberately crafted -- method name never
            # reaches getattr on the Bridge. See WebServer._build_api.
            self._refuse(404, "not found")
            return
        method, allowed = entry
        params = self._read_body()
        if params is None:
            return
        for key in params:
            if key not in allowed:
                self._refuse(400, "bad request")
                return
        try:
            result = method(**params)
            body = json.dumps(result).encode("utf-8")
        except Exception:
            # Bridge is documented never to raise, and every method returns
            # an error envelope instead -- so this is defensive. It has to
            # stay generic: the exception text could carry anything, and this
            # is the process that holds a password.
            self._refuse(500, "internal error")
            return
        self.send_response(200)
        self._common_headers()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- the event stream

    def _serve_events(self):
        """One server-sent-event stream, for the life of one browser tab.

        The push channel that replaces pywebview's evaluate_js. Bridge's own
        bounded queue and pump thread are reused rather than replaced -- this
        handler only ever reads from a queue WebServer._publish fills, so a
        client that stops reading can stall this thread and nothing else, and
        in particular not the thread draining openvpn's stdout.

        No Content-Length and `Connection: close`: the body is unbounded and
        ends when the connection does, which is exactly how a browser's
        EventSource (and app.js's own reader) expects to consume it.
        """
        web = self._web()
        stream = web.add_stream()
        self.close_connection = True
        try:
            self.send_response(200)
            self._common_headers()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            # Nginx and friends buffer streamed responses by default, which
            # would hold every event until the connection closed. Harmless
            # here (nothing is in front of us), and the correct thing to say
            # for anyone who forwards this over a proxy.
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            # An immediate comment frame, so the client's stream is open and
            # readable before the first real event rather than after it.
            self._write_chunk(": open\n\n")
            # Two different intervals: how often this loop wakes up (often, so
            # a closed tab is noticed quickly -- see _client_gone) and how
            # often it actually writes a keep-alive (rarely, because that is
            # traffic). Bounded by the heartbeat so a test can shorten both
            # with one knob.
            poll = min(STREAM_POLL, web.heartbeat)
            next_ping = time.monotonic() + web.heartbeat
            while True:
                try:
                    item = stream.get(timeout=poll)
                except queue.Empty:
                    if self._client_gone():
                        return
                    if time.monotonic() >= next_ping:
                        self._write_chunk(": ping\n\n")
                        next_ping = time.monotonic() + web.heartbeat
                    continue
                if item is _STOP:
                    return
                self._write_chunk("data: %s\n\n" % json.dumps(item))
        except (OSError, ValueError):
            # The client went away mid-write. Routine, not an error: it is
            # how a closed tab is reported.
            return
        finally:
            web.drop_stream(stream)

    def _client_gone(self):
        """Whether the browser has closed this connection. Never raises.

        Waiting for a write to fail is the obvious way to notice a closed
        tab, and it is slow: the first write after the close lands in the
        socket buffer and only the second one, a heartbeat later, raises. A
        closed peer is READABLE at end of file, though, so a zero-timeout
        select plus a peek answers immediately -- which matters because this
        is what starts the "last client left, exit" countdown, and the whole
        point of that rule is that a forgotten tab does not leave this
        process running.

        Readable with data on it is a client that is still there (it should
        not be sending anything on this connection, but that is its business,
        not a reason to hang up).
        """
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def _write_chunk(self, text):
        self.wfile.write(text.encode("utf-8"))
        self.wfile.flush()


class _Server(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer with a back-reference to the WebServer.

    A thread per connection is required, not a nicety: an event stream holds
    its connection open for the life of the tab, and a single-threaded server
    would answer no /api call for as long as one was attached.
    """

    daemon_threads = True
    # Deliberately NOT allow_reuse_address: with an ephemeral port there is
    # nothing to reuse, and leaving it off means a bind can never land on a
    # port another process is still holding.
    allow_reuse_address = False

    def __init__(self, address, handler, web):
        self.web = web
        super().__init__(address, handler)


class WebServer:
    """The loopback server, its token, and the Bridge behind it.

    Owns the Bridge (and so the backend): close() releases both. Construction
    binds the socket, so `port` is real as soon as this returns -- which is
    what lets the caller print a URL before anything is served.
    """

    def __init__(self, backend, host=HOST, port=0, token=None,
                 idle_timeout=IDLE_TIMEOUT, heartbeat=HEARTBEAT,
                 account=None, user=None, persistent=False):
        # Fresh on every launch and never written to disk. 32 bytes of
        # os.urandom, URL-safe, which is what makes it something an attacker
        # cannot guess in the lifetime of one GUI session.
        self.token = token or secrets.token_urlsafe(32)
        self.heartbeat = heartbeat
        self._idle_timeout = idle_timeout
        # `catchfree web --daemon`'s only behavioural difference from the
        # default: see drop_stream, the one place this is read. Everything
        # else about persistence -- detaching, the URL file, SIGTERM -- is
        # cli.py's concern; this class only needs to know not to time itself
        # out when nobody happens to be watching at the moment.
        self._persistent = persistent
        self._lock = threading.Lock()
        self._streams = []
        self._idle_timer = None
        self._stopping = False
        self._stopped = threading.Event()
        self._serving = None
        # account/user only, never a password parameter here -- see Bridge's
        # own default_account/default_user for why. run() resolves these the
        # same way every CLI subcommand resolves credentials (cli.py's
        # load_credentials/resolve_credentials) and passes them through so
        # the login screen can pre-fill, whether or not an auto-login is
        # attempted at all.
        self.bridge = Bridge(backend, on_event=self._publish,
                             default_account=account, default_user=user)
        self.api = self._build_api(self.bridge)
        # 127.0.0.1 explicitly, never 0.0.0.0 and never a name: the kernel
        # will not route a packet from another machine to this socket at all.
        self._http = _Server((host, port), _Handler, self)
        self.host, self.port = self._http.server_address[0], self._http.server_address[1]

    @staticmethod
    def _build_api(bridge):
        """The methods reachable over /api, as bound methods, with their arguments.

        An explicit table of BOUND METHODS, built once, rather than a name
        check followed by getattr(bridge, name): there is no path from a
        request to an attribute lookup at all, so no crafted name -- "close",
        "_push", "_backend", "__class__" -- can reach anything that is not
        written out below. `close` in particular is a real method on Bridge
        and would release the backend out from under the window.

        The second element is the exact set of JSON body keys each method
        accepts; anything else is a 400 rather than a TypeError. They are the
        Python parameter names, because that is what they are: the body is
        applied as **kwargs.
        """
        return {
            "snapshot": (bridge.snapshot, ()),
            "steps": (bridge.steps, ()),
            "status": (bridge.status, ()),
            "stats": (bridge.stats, ()),
            "fleet": (bridge.fleet, ()),
            "logs": (bridge.logs, ("limit",)),
            # No control in the shipped page calls these two -- the settings
            # sheet was removed on 2026-09-07 because nothing read what it
            # wrote (see bridge.py's SETTINGS_DEFAULTS). They stay reachable
            # because they are the wire contract the daemon-side change will
            # need, and because set_settings can only ever write the keys
            # SETTINGS_DEFAULTS names: a caller holding the token can already
            # log in and open tunnels, so this adds no reach it does not have.
            "get_settings": (bridge.get_settings, ()),
            "set_settings": (bridge.set_settings, ("patch",)),
            "login": (bridge.login, ("account", "user", "password",
                                     "sms_code", "send_sms")),
            "connect": (bridge.connect, ("device_id",)),
            "disconnect": (bridge.disconnect, ()),
            # The per-device logbook. No control in the shipped page calls
            # these three yet -- the disconnect prompt is a follow-up -- but
            # they are the wire contract it will use, and add_device_log in
            # particular is the ONE call in this whole project that writes to
            # the Talk2M account. It is reachable only with the capability
            # token, the same token that already permits login and connect,
            # and Bridge refuses an empty message before the backend ever
            # sees it.
            "device_log": (bridge.device_log, ("device_id", "limit")),
            "add_device_log": (bridge.add_device_log,
                               ("device_id", "message", "categories")),
            "log_categories": (bridge.log_categories, ()),
        }

    # -- addresses

    @property
    def authority(self):
        """host:port, the exact string a Host header has to carry."""
        return "%s:%d" % (self.host, self.port)

    @property
    def origin(self):
        return "http://%s" % self.authority

    @property
    def url(self):
        """The URL to open: the origin plus the token, once.

        The token is in the query string for exactly one request -- the
        initial navigation -- because that is the only channel a browser
        being launched from a command line has. app.js removes it from the
        address bar with history.replaceState the moment it has read it, so
        it does not linger in history, in a bookmark, or in a Referer.
        """
        return "%s/?%s=%s" % (self.origin, TOKEN_QUERY,
                              urllib.parse.quote(self.token, safe=""))

    # -- lifecycle

    def start(self):
        """Serve, on a thread of its own. Returns immediately."""
        if self._serving is not None:
            return
        self._serving = threading.Thread(
            target=self._http.serve_forever, args=(SERVE_POLL,),
            name="catchfree-web-http", daemon=True)
        self._serving.start()

    def wait(self):
        """Block until the server stops. Interruptible by Ctrl-C.

        Polled rather than a bare Event.wait(): an uninterruptible wait would
        swallow SIGINT on some platforms, and Ctrl-C has to be a way out of
        this -- it is half of the "never leave a credential-holding server
        running" rule, the other half being the idle exit.
        """
        while not self._stopped.wait(0.5):
            pass

    def stop(self):
        """Stop serving. Idempotent, and safe from any thread but the serving one.

        `_stopping` and `_stopped` are two flags, not one, and the order
        matters: `_stopping` makes this idempotent from the first line, while
        `_stopped` -- what wait() is waiting on -- is only set once the
        listening socket is genuinely closed. One flag would let a caller
        blocked in wait() wake up and find the port still accepting.
        """
        with self._lock:
            if self._stopping:
                return
            self._stopping = True
            streams = list(self._streams)
            timer, self._idle_timer = self._idle_timer, None
        if timer is not None:
            timer.cancel()
        for stream in streams:
            # Best effort: an event loop that misses this still notices
            # within one heartbeat, and its thread is a daemon either way.
            try:
                stream.put_nowait(_STOP)
            except queue.Full:
                pass
        if self._serving is not None:
            # Only when there is a serve_forever loop to stop: shutdown()
            # waits on an event that loop sets, so calling it on a server
            # that was built but never started would block forever.
            self._http.shutdown()
        self._http.server_close()
        self._stopped.set()

    def close(self):
        """Stop, then release the Bridge (and so the backend). Never raises."""
        self.stop()
        self.bridge.close()

    # -- clients

    def add_stream(self):
        """Register one event stream and hand back its queue."""
        stream = queue.Queue(EVENT_QUEUE_SIZE)
        with self._lock:
            self._streams.append(stream)
            timer, self._idle_timer = self._idle_timer, None
        if timer is not None:
            timer.cancel()
        return stream

    def drop_stream(self, stream):
        """Unregister a stream; start the countdown if it was the last one.

        Not for a persistent server: `--daemon` exists precisely so a
        forgotten -- or simply closed -- tab does not take the server down
        with it. Everything else about the countdown (why it exists at all,
        why it is not zero) is unchanged and still applies to the default,
        non-persistent case; see IDLE_TIMEOUT.
        """
        with self._lock:
            if stream in self._streams:
                self._streams.remove(stream)
            if self._streams or self._stopping or self._persistent:
                return
            timer = threading.Timer(self._idle_timeout, self._exit_if_idle)
            timer.daemon = True
            self._idle_timer = timer
        timer.start()

    def _exit_if_idle(self):
        with self._lock:
            if self._streams:
                return
        self.stop()

    def _publish(self, event):
        """Fan one Bridge event out to every open stream. Never blocks, never raises.

        Runs on Bridge's pump thread, which is one hop from the thread
        draining openvpn's stdout -- so the overflow policy is Bridge's own,
        for the same reason (see Bridge._push): when a client's queue is
        full, drop its OLDEST event to make room for this one. A client that
        has fallen behind is better served by catching up to where things are
        now than by replaying a backlog.
        """
        with self._lock:
            streams = list(self._streams)
        for stream in streams:
            try:
                stream.put_nowait(event)
                continue
            except queue.Full:
                pass
            try:
                stream.get_nowait()
            except queue.Empty:
                pass
            try:
                stream.put_nowait(event)
            except queue.Full:
                pass


def _echo(text):
    """print(), flushed. The URL is the one thing this command must not buffer.

    stdout is block-buffered whenever it is not a terminal -- piped into a
    file, read by a test, or captured by a supervisor -- and a URL that
    appears only when the process exits is a URL nobody can open.
    """
    print(text, flush=True)


def run(backend, open_browser=True, host=HOST, port=0, echo=_echo,
        account=None, user=None, password=None, sms_code=None, send_sms=False,
        persistent=False, ready=None):
    """Serve the GUI against `backend` until the last tab closes, or Ctrl-C.

    Returns 0. Never raises for an ordinary shutdown: Ctrl-C is a way out,
    not an error, and a browser that refuses to open is a message, not a
    traceback.

    persistent/ready exist for `catchfree web --daemon` only and change
    nothing about the default call (persistent=False, ready=None): the
    server is built with WebServer's own `persistent` (see its docstring --
    this is the one behavioural difference, the idle-exit rule), and `ready`,
    when given, is called with the started server right after start() and
    before anything is printed or a browser is considered -- which is
    exactly where cli.py hooks in the fork/pipe/URL-file machinery that
    turns this ordinary, blocking call into a detached one from the outside.
    This function itself never forks, backgrounds, or touches a signal
    handler; it does not need to know it is being run that way.

    account/user/password mirror what every other subcommand already does
    with cli.py's load_credentials()/resolve_credentials() -- cmd_web passes
    through whatever they resolved to, unchanged. account/user alone (either
    can be present without the other two) become the Bridge's
    defaultAccount/defaultUser, for the login screen to pre-fill; only when
    all three are present is a login actually attempted, synchronously,
    before the socket is served -- so the first thing a browser ever sees is
    either the fleet (auto-login succeeded), or a login screen that already
    knows why it failed (see Bridge.startup_login()). password lives only in
    this call's stack and the one Bridge.startup_login() and login() make out
    of it; it is never stored on `server`, never logged, and this function
    returns before a browser -- or the printed URL -- can reach anything.

    The printed URL carries the token, and that is deliberate: it is the
    fallback when `webbrowser.open` cannot do anything (a headless box, an
    SSH session), and it is the same secret the browser's own command line
    would carry anyway. It is not a Talk2M credential -- it authorises
    talking to this one process, for as long as it runs.
    """
    server = WebServer(backend, host=host, port=port, account=account, user=user,
                       persistent=persistent)
    try:
        if account and user and password:
            # Before start(): the listening socket already exists (WebServer
            # binds it in __init__), but nothing is being served yet, so no
            # request -- including this process's own browser, once opened --
            # can observe the window between "logged in" and "not yet".
            server.bridge.startup_login(account, user, password,
                                        sms_code=sms_code, send_sms=send_sms)
        server.start()
        if ready is not None:
            ready(server)
        # Printed BEFORE the browser is asked to open, so the URL is on
        # screen even if that call hangs or fails.
        echo("catchfree web: %s" % server.url)
        echo("  the link carries a one-time key for this run; it is not saved anywhere.")
        echo("  the server stops when the last tab closes, or on Ctrl-C.")
        if open_browser:
            try:
                webbrowser.open(server.url)
            except Exception:
                # No browser, no display, a BROWSER env var pointing at
                # nothing: the URL is already printed, which is the whole
                # fallback.
                pass
        server.wait()
    except KeyboardInterrupt:
        echo("")
    finally:
        server.close()
    return 0

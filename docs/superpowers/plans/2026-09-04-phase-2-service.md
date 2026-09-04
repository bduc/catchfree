# Phase 2: the privileged service — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A root service (`catchfreed`) that owns the Talk2M session and the tunnel, driven over a
Unix socket, so `catchfree connect` works as an ordinary user with no `sudo` and the tunnel outlives
the command that started it.

**Architecture:** The daemon is a thin RPC skin over the `Backend` interface phase 1 built — its nine
socket methods are `Backend`'s nine methods, so production wraps `DirectBackend` and tests wrap
`FakeBackend`, making the whole daemon testable without root, network or an account. `ServiceBackend`
implements the same interface over the socket, so the CLI cannot tell which one it holds. Wire format
and redaction live in a separate pure module so they can be tested without a socket.

**Tech Stack:** Python 3.9+, standard library only. `socketserver`, `socket` (AF_UNIX, `SO_PEERCRED`),
`threading`, `queue`, `json`. Tests use `unittest`.

## Global Constraints

- **Python 3.9+.** No `X | Y` annotations at runtime, no `match`.
- **Standard library only — this is the phase where that rule earns its keep.** `catchfreed` runs as
  root. Nothing from PyPI may be imported by anything in `catchfree/` outside a future `gui/`.
- **`tests/` is a package.** `tests/__init__.py` must stay committed.
- **Tests must not require root, spawn openvpn, touch the route table, reach the network, or call
  Talk2M.** Every daemon test binds its socket inside a `tempfile.mkdtemp()` and wraps `FakeBackend`.
- **Never print, log, return or transmit `userCertificate.pvk`, `cert`, `ca`, or a password.** The
  daemon holds credentials in memory and streams events to unprivileged clients — `rpc.scrub` runs on
  everything leaving the process, and there is a test for it.
- **No daemon-wide lock around request handlers.** `ConnectSession` is already correctly locked and
  `status()` is already lock-free; holding a daemon lock across a 60s `connect` would block every
  status poll. The daemon's lock guards session lifecycle only, in short critical sections.
- **A slow client must never stall the tunnel.** Event delivery is a bounded per-connection queue
  that drops its oldest entry when full. The emit path runs on `ConnectSession`'s pump thread, which
  is what drains openvpn's stdout — blocking it hangs openvpn.
- **Commit style:** imperative sentence case, no `feat:` prefixes, every commit ends with
  `Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>`.
- **Report the test counts you get** rather than matching a number this plan predicts; review fixes
  add tests.

## One reconciliation with the spec

The design's §2 state machine reads `IDLE → AUTHENTICATING → AUTHENTICATED → CONNECTING → CONNECTED
→ DISCONNECTING`, but `status()["state"]` only ever carries the four `State` values, and phase 1
established as a hard invariant that **every backend returns the same status keys in every state** —
there is a test deriving its expectation from `ConnectSession` itself to stop that drifting. Inventing
two extra values that `DirectBackend` and `FakeBackend` never produce would break the parity the GUI
depends on.

So logged-in-ness is carried by `hello()["owner"]` and the `login` response, not by `state`. If a
front-end needs "authenticated but idle", that is `owner is not None and state == "idle"`.

## What phase 1 already provides

Exact signatures, verified against the tree at the time of writing:

```python
# catchfree/backend.py
STATUS_NAMES = {1: "disabled", 2: "offline", 3: "online", 4: "waking", 5: "approval"}
LOG_LIMIT = 500
class LoginResult(NamedTuple):
    status: str; fleet: List[dict]; two_step: Optional[dict] = None; user_id: Optional[int] = None
def fleet_rows(startup) -> list          # id,name,sn,description,lanIp,subnetMask,vpnIp,status
def idle_status() -> dict                # conflict,device,gateway,ifname,routeMode,routes,since,state,vpnIp
class Backend(abc.ABC):                  # the nine the socket exposes
    login(account, user, password, sms_code=None, send_sms=False) -> LoginResult
    fleet() -> list
    connect(device_id) -> dict           # a status dict
    disconnect() -> None
    status() -> dict
    logs(limit=200) -> list              # of Event
    subscribe(callback) -> None          # callback(Event)
    dump(**kwargs) -> dict
    logout() -> None
class DirectBackend(Backend):  def __init__(self, server=None, api_factory=None, session_factory=None)
class FakeBackend(Backend):    def __init__(self, delay=0.0, fail_at=None, devices=None)

# catchfree/session.py
class State:  IDLE="idle"; CONNECTING="connecting"; CONNECTED="connected"; DISCONNECTING="disconnecting"
STEPS = ("endpoint", "tunnel", "registered", "device", "route")
class Event(NamedTuple):  step: str; status: str; message: str; detail: str = ""

# catchfree/errors.py
class Fault(NamedTuple):  code; name; message; hint; raw
class Talk2MError(Exception):  def __init__(self, message, fault=None)   # .fault

# catchfree/cli.py
def make_backend(name, server) -> Backend
```

`cli.main` prints `error: <message> (code N)` plus the fault's `hint` on the next line when the
exception carries a `.fault`. Construct a `Fault` for service-connection failures and the CLI prints
the fix for free.

## File structure

| path | responsibility | new? |
|---|---|---|
| `catchfree/rpc.py` | wire format, framing, `scrub` — pure, no I/O | create |
| `catchfree/daemon.py` | `Service` state + socket server + `python3 -m catchfree.daemon` | create |
| `catchfree/service.py` | `ServiceBackend` — the client side of the socket | create |
| `catchfree/cli.py` | `--backend service`, `auto` resolution, direct-while-service guard | modify |
| `packaging/catchfreed.service` | systemd unit | create |
| `tests/test_rpc.py`, `test_daemon.py`, `test_service_backend.py` | | create |

Not in this phase: the GUI (phase 3), `.deb`/zipapp/PyInstaller packaging (phase 4), Windows (phase 5).

---

### Task 1: The wire format and the scrub

**Files:**
- Create: `catchfree/rpc.py`
- Test: `tests/test_rpc.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `MAX_LINE`; `FrameError`; `encode(obj) -> str`; `request(request_id, method, params=None)
  -> dict`; `ok(request_id, result) -> dict`; `fail(request_id, code, message, hint="") -> dict`;
  `event(payload) -> dict`; `decode(line) -> dict`; `decode_request(line) -> (id, method, params)`;
  `REDACTED`; `scrub(value, secrets) -> value`.

- [ ] **Step 1: Write the failing tests**

`tests/test_rpc.py`:

```python
import unittest

from catchfree import rpc


class EncodeTests(unittest.TestCase):
    def test_a_frame_is_one_line(self):
        line = rpc.encode({"a": 1, "b": "two"})
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(line.count("\n"), 1)

    def test_embedded_newlines_do_not_split_a_frame(self):
        # openvpn log lines reach the wire; one containing \n must not become two frames.
        line = rpc.encode({"message": "first\nsecond"})
        self.assertEqual(line.count("\n"), 1)
        self.assertEqual(rpc.decode(line)["message"], "first\nsecond")

    def test_non_ascii_survives(self):
        line = rpc.encode({"name": "Brasserie Star d'Algérie"})
        self.assertEqual(rpc.decode(line)["name"], "Brasserie Star d'Algérie")


class DecodeTests(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(rpc.decode(rpc.encode({"id": 7})), {"id": 7})

    def test_not_json(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode("{not json")

    def test_not_an_object(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode("[1, 2, 3]\n")

    def test_oversized_frame_is_refused(self):
        # An unprivileged client is on the other end; it must not be able to make
        # the daemon buffer without limit.
        with self.assertRaises(rpc.FrameError):
            rpc.decode("x" * (rpc.MAX_LINE + 1))


class RequestTests(unittest.TestCase):
    def test_decodes_id_method_params(self):
        line = rpc.encode(rpc.request(3, "connect", {"device": "PUMP-7"}))
        self.assertEqual(rpc.decode_request(line), (3, "connect", {"device": "PUMP-7"}))

    def test_params_default_to_empty(self):
        self.assertEqual(rpc.decode_request(rpc.encode({"id": 1, "method": "status"})),
                         (1, "status", {}))

    def test_missing_method_is_refused(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode_request(rpc.encode({"id": 1}))

    def test_method_must_be_a_string(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode_request(rpc.encode({"id": 1, "method": 42}))

    def test_params_must_be_an_object(self):
        with self.assertRaises(rpc.FrameError):
            rpc.decode_request(rpc.encode({"id": 1, "method": "status", "params": [1]}))


class ResponseTests(unittest.TestCase):
    def test_ok_shape(self):
        self.assertEqual(rpc.ok(1, {"state": "idle"}),
                         {"id": 1, "ok": True, "result": {"state": "idle"}})

    def test_fail_carries_a_hint(self):
        frame = rpc.fail(1, "NotLoggedIn", "not logged in", "run catchfree list first")
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["error"]["hint"], "run catchfree list first")

    def test_event_shape(self):
        self.assertEqual(rpc.event({"step": "tunnel"}), {"event": {"step": "tunnel"}})


class ScrubTests(unittest.TestCase):
    def test_a_password_is_removed_from_a_string(self):
        self.assertEqual(rpc.scrub("user=bob pass=hunter2", ["hunter2"]),
                         "user=bob pass=%s" % rpc.REDACTED)

    def test_key_material_is_removed_even_when_it_is_not_a_known_secret(self):
        # Defence in depth: openvpn at verb 3 does not print keys, but "does not
        # today" is not worth betting a private key on.
        blob = "-----BEGIN PRIVATE KEY-----\nMIIE...\n-----END PRIVATE KEY-----"
        self.assertEqual(rpc.scrub(blob, []), rpc.REDACTED)

    def test_it_walks_nested_structures(self):
        payload = {"a": ["hunter2", {"b": "x hunter2 y"}], "c": 3}
        cleaned = rpc.scrub(payload, ["hunter2"])
        self.assertEqual(cleaned["a"][0], rpc.REDACTED)
        self.assertEqual(cleaned["a"][1]["b"], "x %s y" % rpc.REDACTED)
        self.assertEqual(cleaned["c"], 3)

    def test_empty_and_none_secrets_are_ignored(self):
        # A falsy secret would otherwise match everywhere and redact the world.
        self.assertEqual(rpc.scrub("nothing to hide", ["", None]), "nothing to hide")

    def test_it_does_not_mutate_its_input(self):
        payload = {"a": "hunter2"}
        rpc.scrub(payload, ["hunter2"])
        self.assertEqual(payload["a"], "hunter2")

    def test_key_material_in_bytes_does_not_slip_through(self):
        # bytes is how key material arrives from a subprocess read without text=True.
        blob = b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
        self.assertEqual(rpc.scrub({"pvk": blob}, [])["pvk"], rpc.REDACTED)

    def test_a_secret_inside_bytes_is_removed(self):
        self.assertEqual(rpc.scrub(b"pass=hunter2", ["hunter2"]),
                         "pass=%s" % rpc.REDACTED)

    def test_overlapping_secrets_leak_nothing_in_either_order(self):
        # Replacing the shorter first would leave the tail of the longer one.
        for order in (["hunter2", "hunter2x"], ["hunter2x", "hunter2"]):
            self.assertEqual(rpc.scrub("token=hunter2x", order),
                             "token=%s" % rpc.REDACTED, "order %r leaked" % (order,))

    def test_a_secret_used_as_a_dict_key_is_removed(self):
        self.assertEqual(list(rpc.scrub({"hunter2": "value"}, ["hunter2"])),
                         [rpc.REDACTED])

    def test_a_non_string_secret_does_not_raise(self):
        self.assertEqual(rpc.scrub("pin=1234", [1234]), "pin=%s" % rpc.REDACTED)

    def test_a_bytes_secret_is_decoded_before_matching(self):
        # str(b"hunter2") is "b'hunter2'", which never matches the plaintext.
        self.assertEqual(rpc.scrub("pass=hunter2", [b"hunter2"]),
                         "pass=%s" % rpc.REDACTED)

    def test_a_contained_secret_is_redacted_whole_in_either_order(self):
        # Guards the longest-first sort in the current implementation, not a defect in the previous one.
        for order in (["abc", "abcd"], ["abcd", "abc"]):
            self.assertEqual(rpc.scrub("x=abcd", order), "x=%s" % rpc.REDACTED,
                             "order %r left a fragment" % (order,))

    def test_a_regex_metacharacter_in_a_secret_is_matched_literally(self):
        # A password of "a.c" must not match "abc". Guards the hazard the re.sub switch introduced.
        self.assertEqual(rpc.scrub("p=abc", ["a.c"]), "p=abc")
        self.assertEqual(rpc.scrub("p=a.c", ["a.c"]), "p=%s" % rpc.REDACTED)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_rpc -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.rpc'`

- [ ] **Step 3: Write `catchfree/rpc.py`**

```python
"""The wire format, and the scrub that runs before anything leaves the process.

Newline-delimited JSON, one frame per line. Kept apart from daemon.py so the
framing can be tested without a socket, and so exactly one module decides what a
frame looks like.
"""

import json

# A fleet of a few hundred devices serialises to roughly 100 KB, so a megabyte is
# generous. The cap exists because an unprivileged client is on the other end and
# must not be able to make the daemon buffer without limit.
MAX_LINE = 1 << 20


class FrameError(Exception):
    """A line that is not a frame we can act on."""


def encode(obj):
    """One frame, newline-terminated.

    json.dumps escapes newlines inside strings, so an openvpn log line containing
    one cannot split a frame in two.
    """
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n"


def request(request_id, method, params=None):
    return {"id": request_id, "method": method, "params": params or {}}


def ok(request_id, result):
    return {"id": request_id, "ok": True, "result": result}


def fail(request_id, code, message, hint=""):
    return {"id": request_id, "ok": False,
            "error": {"code": code, "message": message, "hint": hint}}


def event(payload):
    return {"event": payload}


def decode(line):
    """A line from the wire -> a dict. Raises FrameError on anything else."""
    if len(line) > MAX_LINE:
        raise FrameError("frame too large (%d bytes)" % len(line))
    try:
        frame = json.loads(line)
    except ValueError as exc:
        raise FrameError("not JSON: %s" % exc) from None
    if not isinstance(frame, dict):
        raise FrameError("frame is %s, not an object" % type(frame).__name__)
    return frame


def decode_request(line):
    """-> (id, method, params). Raises FrameError if it is not a request."""
    frame = decode(line)
    if "method" not in frame:
        raise FrameError("no method")
    method = frame["method"]
    if not isinstance(method, str):
        raise FrameError("method is not a string")
    params = frame.get("params", {})
    if not isinstance(params, dict):
        raise FrameError("params is not an object")
    return frame.get("id"), method, params


REDACTED = "[redacted]"


def scrub(value, secrets):
    """Replace every secret anywhere in a nested structure, without mutating the input.

    Nothing leaves the daemon without passing through here. The daemon is the only
    process holding both the password and the OpenVPN private key, and its clients
    are unprivileged.

    Two limits worth knowing. Values that are neither text nor a container -- a bare
    JSON number, say -- pass through untouched, so a numeric secret must be embedded
    in a string to be caught. And two *distinct* secrets that overlap in the text
    without one containing the other can leave a fragment of the loser behind; the
    daemon holds one secret at a time, which is why that is acceptable here.
    """
    live = []
    for secret in secrets:
        if not secret:
            continue
        if isinstance(secret, (bytes, bytearray)):
            secret = secret.decode("utf-8", "replace")
        live.append(str(secret))
    # Longest first so the alternation prefers the longer of two overlapping secrets,
    # and tie-broken by value so behaviour does not depend on set iteration order.
    # One re.sub pass never rescans what it has already replaced.
    ordered = sorted(set(live), key=lambda s: (-len(s), s))
    pattern = re.compile("|".join(re.escape(s) for s in ordered)) if ordered else None

    def clean(text):
        if "PRIVATE KEY" in text:
            return REDACTED
        return pattern.sub(REDACTED, text) if pattern is not None else text

    def walk(node):
        if isinstance(node, str):
            return clean(node)
        if isinstance(node, (bytes, bytearray)):
            # Not JSON-serialisable anyway, and bytes is how key material arrives
            # from a subprocess read without text=True.
            return clean(node.decode("utf-8", "replace"))
        if isinstance(node, dict):
            # A key that is itself a secret collapses to the marker, so two such
            # keys would collide and one entry would be lost. Hiding too much is
            # the safe direction, and this protocol's keys are fixed field names.
            return {(clean(key) if isinstance(key, str) else key): walk(item)
                    for key, item in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(item) for item in node]
        return node

    return walk(value)
```

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m unittest tests.test_rpc -v`
Expected: PASS, 18 tests.

- [ ] **Step 5: Commit**

```bash
git add catchfree/rpc.py tests/test_rpc.py
git commit -m "Add the service wire format and the outbound scrub

Newline-delimited JSON with a frame cap, because an unprivileged client is
on the other end. scrub runs on everything leaving the daemon: it is the
only process holding the password and the OpenVPN private key.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: The service state object

**Files:**
- Create: `catchfree/daemon.py`
- Test: `tests/test_daemon.py`

**Interfaces:**
- Consumes: `catchfree.rpc`, `catchfree.backend.DirectBackend`/`FakeBackend`/`idle_status`,
  `catchfree.errors.Talk2MError`, `catchfree.session.Event`.
- Produces: `DEFAULT_SOCKET = "/run/catchfree/sock"`; `IDLE_TIMEOUT = 1800`; `EVENT_QUEUE = 256`;
  `Peer(pid, uid, gid)` NamedTuple; `Subscriber` with `.put(payload)`, `.get(timeout)`, `.dropped`;
  `Service(backend_factory=None, idle_timeout=IDLE_TIMEOUT, clock=time.time)` with `.call(method,
  params, peer) -> dict`, `.add_subscriber() -> Subscriber`, `.remove_subscriber(sub)`,
  `.owner`, `.reap_if_idle() -> bool`.

This task builds the state object and its dispatch, with no socket at all — the socket is Task 3.
That split is deliberate: everything interesting about ownership, locking and event fan-out is
testable by calling `Service.call()` directly.

- [ ] **Step 1: Write the failing tests**

`tests/test_daemon.py`:

```python
import unittest

from catchfree import daemon
from catchfree.backend import FakeBackend
from catchfree.errors import Talk2MError

ALICE = daemon.Peer(pid=100, uid=1000, gid=1000)
BOB = daemon.Peer(pid=200, uid=1001, gid=1001)

CREDS = {"account": "Acme", "user": "bob", "password": "hunter2"}


def make_service(**kwargs):
    return daemon.Service(backend_factory=lambda: FakeBackend(), **kwargs)


class HelloTests(unittest.TestCase):
    def test_hello_needs_no_login_and_reports_no_owner(self):
        service = make_service()
        result = service.call("hello", {}, ALICE)
        self.assertIn("version", result)
        self.assertIn("login", result["methods"])
        self.assertIsNone(result["owner"])
        self.assertEqual(result["state"], "idle")

    def test_unknown_method_is_refused(self):
        service = make_service()
        with self.assertRaises(Talk2MError):
            service.call("rm_rf", {}, ALICE)


class LoginTests(unittest.TestCase):
    def test_login_returns_the_fleet_and_records_the_owner(self):
        service = make_service()
        result = service.call("login", CREDS, ALICE)
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["fleet"])
        self.assertEqual(service.owner.uid, ALICE.uid)

    def test_the_password_is_never_in_a_result(self):
        service = make_service()
        result = service.call("login", CREDS, ALICE)
        self.assertNotIn("hunter2", repr(result))

    def test_a_second_user_cannot_take_over_the_session(self):
        service = make_service()
        service.call("login", CREDS, ALICE)
        with self.assertRaises(Talk2MError) as caught:
            service.call("connect", {"device": "MACHINE-042"}, BOB)
        message = str(caught.exception)
        self.assertIn("1000", message, "the refusal should name who holds it")

    def test_the_same_user_may_use_several_clients(self):
        service = make_service()
        service.call("login", CREDS, ALICE)
        other_client = daemon.Peer(pid=999, uid=ALICE.uid, gid=ALICE.gid)
        self.assertTrue(service.call("fleet", {}, other_client))


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service()
        self.service.call("login", CREDS, ALICE)

    def test_connect_then_status_then_disconnect(self):
        self.service.call("connect", {"device": "MACHINE-042"}, ALICE)
        self.assertEqual(self.service.call("status", {}, ALICE)["state"], "connected")
        self.service.call("disconnect", {}, ALICE)
        self.assertEqual(self.service.call("status", {}, ALICE)["state"], "idle")

    def test_status_has_the_same_keys_as_the_backend(self):
        from catchfree.backend import idle_status
        self.assertEqual(set(self.service.call("status", {}, ALICE)), set(idle_status()))

    def test_connect_before_login_is_refused(self):
        service = make_service()
        with self.assertRaises(Talk2MError):
            service.call("connect", {"device": "MACHINE-042"}, ALICE)

    def test_logout_clears_the_owner(self):
        self.service.call("logout", {}, ALICE)
        self.assertIsNone(self.service.owner)

    def test_logs_come_back_as_frames_not_namedtuples(self):
        self.service.call("connect", {"device": "MACHINE-042"}, ALICE)
        entries = self.service.call("logs", {}, ALICE)
        self.assertTrue(entries)
        self.assertEqual(sorted(entries[0]), ["detail", "message", "status", "step"])


class SubscriberTests(unittest.TestCase):
    def test_a_full_queue_drops_the_oldest_rather_than_blocking(self):
        # The emit path runs on ConnectSession's pump thread, which is what drains
        # openvpn's stdout. Blocking it hangs openvpn.
        sub = daemon.Subscriber(maxsize=2)
        for n in range(5):
            sub.put({"n": n})
        self.assertEqual(sub.dropped, 3)
        self.assertEqual(sub.get(0)["n"], 3, "the oldest should have been dropped")

    def test_events_reach_subscribers(self):
        service = make_service()
        sub = service.add_subscriber()
        service.call("login", CREDS, ALICE)
        service.call("connect", {"device": "MACHINE-042"}, ALICE)
        steps = []
        while True:
            payload = sub.get(0)
            if payload is None:
                break
            if payload["status"] == "ok":
                steps.append(payload["step"])
        from catchfree.session import STEPS
        self.assertEqual([s for s in steps if s in STEPS][:5], list(STEPS))

    def test_a_removed_subscriber_stops_receiving(self):
        service = make_service()
        sub = service.add_subscriber()
        service.remove_subscriber(sub)
        service.call("login", CREDS, ALICE)
        service.call("connect", {"device": "MACHINE-042"}, ALICE)
        self.assertIsNone(sub.get(0))

    def test_the_password_never_reaches_an_event(self):
        service = make_service()
        sub = service.add_subscriber()
        service.call("login", CREDS, ALICE)
        service._on_event(_event_carrying("the password is hunter2"))
        self.assertNotIn("hunter2", repr(sub.get(0)))


def _event_carrying(message):
    from catchfree.session import Event
    return Event("log", "ok", message)


class IdleTests(unittest.TestCase):
    def test_an_idle_session_is_reaped(self):
        now = [1000.0]
        service = make_service(idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        now[0] += 61
        self.assertTrue(service.reap_if_idle())
        self.assertIsNone(service.owner)

    def test_activity_postpones_the_reaper(self):
        now = [1000.0]
        service = make_service(idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        now[0] += 50
        service.call("status", {}, ALICE)
        now[0] += 50
        self.assertFalse(service.reap_if_idle())

    def test_a_subscribed_client_stops_the_reaper(self):
        now = [1000.0]
        service = make_service(idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        service.add_subscriber()
        now[0] += 10 ** 6
        self.assertFalse(service.reap_if_idle(), "someone is still watching")

    def test_a_live_tunnel_never_times_out(self):
        now = [1000.0]
        service = make_service(idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        service.call("connect", {"device": "MACHINE-042"}, ALICE)
        now[0] += 10 ** 6
        self.assertFalse(service.reap_if_idle())

    def test_a_strangers_poll_does_not_keep_a_session_alive(self):
        # The reaper asks whether the owner is still around; a stranger polling
        # hello is not evidence that they are.
        now = [1000.0]
        service = make_service(idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        for _ in range(5):
            now[0] += 20
            service.call("hello", {}, BOB)
        self.assertTrue(service.reap_if_idle())


class ConcurrentLoginTests(unittest.TestCase):
    def test_a_second_login_in_flight_is_refused_rather_than_clobbering_secrets(self):
        # Both logins passing the ownership guard would leave the first user's
        # password out of the scrub list while their login was still running.
        import threading
        started = threading.Event()
        release = threading.Event()

        class SlowFake(FakeBackend):
            def login(self, account, user, password, sms_code=None, send_sms=False):
                started.set()
                release.wait(5)
                return super().login(account, user, password,
                                     sms_code=sms_code, send_sms=send_sms)

        service = daemon.Service(backend_factory=lambda: SlowFake())
        first = threading.Thread(
            target=lambda: service.call("login", CREDS, ALICE), daemon=True)
        first.start()
        self.assertTrue(started.wait(5), "the first login never started")
        with self.assertRaises(Talk2MError) as caught:
            service.call("login", dict(CREDS, password="other"), BOB)
        self.assertIn("progress", str(caught.exception).lower())
        release.set()
        first.join(5)
        self.assertEqual(service.owner.uid, ALICE.uid)

    def test_a_login_that_fails_does_not_leave_the_flag_stuck(self):
        class FailingFake(FakeBackend):
            def login(self, account, user, password, sms_code=None, send_sms=False):
                raise Talk2MError("Incorrect account, user or password.")

        service = daemon.Service(backend_factory=lambda: FailingFake())
        with self.assertRaises(Talk2MError):
            service.call("login", CREDS, ALICE)
        # A stuck flag would lock everyone out of the daemon until it restarted.
        with self.assertRaises(Talk2MError) as caught:
            service.call("login", CREDS, ALICE)
        self.assertNotIn("progress", str(caught.exception).lower())

    def test_a_successful_login_settles_owner_and_secrets_together(self):
        # The race this guards would leave one settled and the other not.
        service = make_service()
        service.call("login", CREDS, ALICE)
        self.assertEqual(service.owner.uid, ALICE.uid)
        self.assertEqual(service._secrets, [CREDS["password"]])
        self.assertFalse(service._authenticating)

    def test_a_failed_login_settles_nothing_and_forgets_its_password(self):
        class FailingFake(FakeBackend):
            def login(self, account, user, password, sms_code=None, send_sms=False):
                raise Talk2MError("Incorrect account, user or password.")

        service = daemon.Service(backend_factory=lambda: FailingFake())
        with self.assertRaises(Talk2MError):
            service.call("login", CREDS, ALICE)
        self.assertIsNone(service.owner)
        self.assertEqual(service._secrets, [])
        self.assertFalse(service._authenticating)

    def test_a_two_step_challenge_does_not_claim_ownership(self):
        # two_step_required is not a successful login; nobody owns the session yet,
        # and the password must stay scrubbed for the retry.
        service = daemon.Service(backend_factory=lambda: FakeBackend(fail_at="login"))
        result = service.call("login", CREDS, ALICE)
        self.assertEqual(result["status"], "two_step_required")
        self.assertIsNone(service.owner)
        self.assertFalse(service._authenticating)
        # The client will resend this same password with an smsCode; forgetting
        # it here would leave that retry's scrub list empty for no reason.
        self.assertEqual(service._secrets, [CREDS["password"]])

    def test_a_pending_two_step_password_survives_another_users_login(self):
        # A is mid-challenge, so their password must stay scrubbed. B logging in
        # must not wipe it out of the list.
        service = daemon.Service(backend_factory=lambda: FakeBackend(fail_at="login"))
        result = service.call("login", CREDS, ALICE)
        self.assertEqual(result["status"], "two_step_required")
        self.assertIn(CREDS["password"], service._secrets)
        service.call("login", dict(CREDS, password="bobs-password"), BOB)
        self.assertIn(CREDS["password"], service._secrets,
                      "a pending two-step password must stay scrubbed")
        self.assertIn("bobs-password", service._secrets)

    def test_logout_clears_every_secret(self):
        service = daemon.Service(backend_factory=lambda: FakeBackend(fail_at="login"))
        service.call("login", CREDS, ALICE)                    # two-step, password kept
        service.call("login", dict(CREDS, password="second"), ALICE)
        service.call("logout", {}, ALICE)
        self.assertEqual(service._secrets, [])


class ReadAccessTests(unittest.TestCase):
    def setUp(self):
        self.service = make_service()
        self.service.call("login", CREDS, ALICE)

    def test_status_and_hello_stay_open_to_anyone(self):
        # A non-owner needs to learn that someone else holds the session.
        self.assertEqual(self.service.call("hello", {}, BOB)["owner"], ALICE.uid)
        self.assertIn("state", self.service.call("status", {}, BOB))

    def test_account_data_is_owner_only(self):
        for method, params in (("fleet", {}), ("logs", {}), ("dump", {})):
            with self.assertRaises(Talk2MError, msg="%s was readable by a non-owner" % method):
                self.service.call(method, params, BOB)

    def test_the_owner_can_still_read_all_of_it(self):
        self.assertTrue(self.service.call("fleet", {}, ALICE))
        self.assertIsInstance(self.service.call("logs", {}, ALICE), list)
        self.assertIn("meta", self.service.call("dump", {}, ALICE))

    def test_a_non_owner_sees_the_state_but_not_which_site(self):
        self.service.call("connect", {"device": "MACHINE-042"}, ALICE)
        seen = self.service.call("status", {}, BOB)
        self.assertEqual(seen["state"], "connected")
        self.assertIsNone(seen["device"], "a non-owner must not learn the site")
        self.assertIsNone(seen["gateway"])
        self.assertEqual(seen["routes"], [])

    def test_a_non_owner_gets_the_same_keys_as_the_owner(self):
        # Front-ends are built against one status shape; withholding values must
        # not become withholding keys.
        self.service.call("connect", {"device": "MACHINE-042"}, ALICE)
        self.assertEqual(set(self.service.call("status", {}, BOB)),
                         set(self.service.call("status", {}, ALICE)))

    def test_the_owner_still_sees_everything(self):
        self.service.call("connect", {"device": "MACHINE-042"}, ALICE)
        seen = self.service.call("status", {}, ALICE)
        self.assertEqual(seen["device"]["name"], "MACHINE-042")
        self.assertTrue(seen["routes"])

    def test_a_non_owner_cannot_disconnect_or_log_out_the_session(self):
        for method in ("disconnect", "logout"):
            with self.assertRaises(Talk2MError, msg="%s was allowed" % method):
                self.service.call(method, {}, BOB)

    def test_subscribe_is_owner_only(self):
        service = make_service()
        service.call("login", CREDS, ALICE)
        with self.assertRaises(Talk2MError):
            service.subscribe(BOB)
        self.assertIsInstance(service.subscribe(ALICE), daemon.Subscriber)

    def test_a_subscription_does_not_survive_the_session(self):
        # A former owner keeping the connection open must not receive the next
        # owner's stream -- it names the customer site and its network.
        service = make_service()
        service.call("login", CREDS, ALICE)
        stale = service.subscribe(ALICE)
        service.call("logout", {}, ALICE)
        service.call("login", dict(CREDS, password="bobs-password"), BOB)
        service.call("connect", {"device": "MACHINE-042"}, BOB)
        self.assertIsNone(stale.get(0), "a stale subscriber received the new session's events")

    def test_a_stale_subscriber_does_not_pin_the_reaper(self):
        now = [1000.0]
        service = make_service(idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        service.subscribe(ALICE)
        service.call("logout", {}, ALICE)
        service.call("login", CREDS, ALICE)
        now[0] += 10 ** 6
        self.assertTrue(service.reap_if_idle(), "a detached subscriber still pinned the reaper")

    def test_subscribe_cannot_attach_around_a_logout(self):
        # Forced interleaving, not a hope: the ownership check blocks, and a logout
        # runs on another thread while it is blocked. If the check and the append
        # are separate lock acquisitions, the logout completes in between and the
        # subscriber lands in a session nobody authorized it against.
        import threading
        service = make_service()
        service.call("login", CREDS, ALICE)

        checking = threading.Event()
        proceed = threading.Event()
        original = service._require_owner

        def blocking_require_owner(peer):
            result = original(peer)
            checking.set()
            proceed.wait(5)
            return result

        service._require_owner = blocking_require_owner
        attached = []
        subscriber = threading.Thread(
            target=lambda: attached.append(service.subscribe(ALICE)), daemon=True)
        subscriber.start()
        self.assertTrue(checking.wait(5), "the ownership check never ran")

        logout = threading.Thread(
            target=lambda: service.call("logout", {}, ALICE), daemon=True)
        logout.start()
        logout.join(0.5)          # blocked on the lock if subscribe holds it
        proceed.set()
        subscriber.join(5)
        logout.join(5)
        service._require_owner = original

        self.assertEqual(service._subscribers, [],
                         "a subscription attached around a logout survived it")
        service.call("login", dict(CREDS, password="bobs"), BOB)
        service.call("connect", {"device": "MACHINE-042"}, BOB)
        self.assertTrue(attached, "subscribe did not return")
        self.assertIsNone(attached[0].get(0),
                          "the stale subscription received the next owner's events")

    def test_a_subscription_made_during_a_reap_does_not_survive_it(self):
        # reap_if_idle releases the lock across backend.logout(), and the owner is
        # still the owner throughout that window, so they can legitimately
        # subscribe in the middle of their own session being reaped.
        import threading
        in_logout = threading.Event()
        release = threading.Event()

        class SlowLogout(FakeBackend):
            def logout(self):
                in_logout.set()
                release.wait(5)
                return super().logout()

        now = [1000.0]
        service = daemon.Service(backend_factory=lambda: SlowLogout(),
                                 idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        now[0] += 61
        reaper = threading.Thread(target=service.reap_if_idle, daemon=True)
        reaper.start()
        self.assertTrue(in_logout.wait(5), "the reaper never reached logout")
        sub = service.subscribe(ALICE)
        release.set()
        reaper.join(5)
        self.assertEqual(service._subscribers, [],
                         "a subscription attached during the reap survived it")
        service.call("login", dict(CREDS, password="bobs"), BOB)
        service.call("connect", {"device": "MACHINE-042"}, BOB)
        self.assertIsNone(sub.get(0), "it received the next owner's events")

    def test_a_subscriber_pins_the_reaper_until_the_client_goes(self):
        # The reaper never has subscribers to clear, because one subscriber is
        # enough to stop it. They go when the connection does, or at logout.
        now = [1000.0]
        service = make_service(idle_timeout=60, clock=lambda: now[0])
        service.call("login", CREDS, ALICE)
        sub = service.subscribe(ALICE)
        now[0] += 61
        self.assertFalse(service.reap_if_idle(), "a watcher should stop the reaper")
        service.remove_subscriber(sub)
        self.assertTrue(service.reap_if_idle(), "with the watcher gone it should reap")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_daemon -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.daemon'`

- [ ] **Step 3: Write `catchfree/daemon.py` (state object only)**

```python
class Service:
    """Shared state: one Backend, one owner, one short-lived lock.

    The lock guards session lifecycle (the backend object, the owner, the secrets)
    and nothing else. It is deliberately not held across connect: ConnectSession is
    already correctly locked internally and its status() is lock-free, and holding a
    lock here across a 60-second connect would block every status poll.

    Access policy: `hello` answers anyone in the group and reveals the owner; `status`
    answers anyone but is redacted for non-owners; every method that returns account
    data (`fleet`, `logs`, `dump`) or touches the session (`connect`, `disconnect`,
    `logout`) requires being the owner.
    """

    def __init__(self, backend_factory=None, idle_timeout=IDLE_TIMEOUT, clock=time.time):
        self._new_backend = backend_factory or (lambda: DirectBackend())
        self._backend = None
        self._lock = threading.RLock()
        self._owner = None
        self._secrets = []
        self._authenticating = False
        self._subscribers = []
        self._idle_timeout = idle_timeout
        self._clock = clock
        self._last_activity = clock()

    # -- properties

    @property
    def owner(self):
        with self._lock:
            return self._owner

    # -- subscribers

    def add_subscriber(self, maxsize=EVENT_QUEUE):
        sub = Subscriber(maxsize)
        with self._lock:
            self._subscribers.append(sub)
        return sub

    def subscribe(self, peer, maxsize=EVENT_QUEUE):
        """Attach an event stream. Owner only -- events name the customer site.

        The stream carries device names, VPN endpoints, LAN subnets and raw
        openvpn output, which is what do_logs refuses a non-owner and what
        do_status withholds.

        The check and the attach are one critical section on purpose: checking
        under one acquisition and appending under another lets a session end in
        between, and the subscription then belongs to a session nobody
        authorized it against.
        """
        sub = Subscriber(maxsize)
        with self._lock:
            self._require_owner(peer)
            self._subscribers.append(sub)
            self._last_activity = self._clock()
        return sub

    def remove_subscriber(self, sub):
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    def _on_event(self, event):
        with self._lock:
            secrets, subscribers = list(self._secrets), list(self._subscribers)
        payload = rpc.scrub(_event_frame(event), secrets)
        for sub in subscribers:
            sub.put(payload)

    # -- dispatch

    def call(self, method, params, peer):
        handler = getattr(self, "do_" + method, None) if method in METHODS else None
        if handler is None:
            raise Talk2MError("unknown method %r" % method)
        with self._lock:
            owner = self._owner
        # The reaper is asking "is the owner still there"; a stranger polling
        # the socket is not evidence that they are, so only the owner (or
        # anyone at all, while the session is unclaimed) can postpone it.
        if owner is None or peer.uid == owner.uid:
            self._last_activity = self._clock()
        return handler(params, peer)

    def _require_owner(self, peer):
        with self._lock:
            owner = self._owner
        if owner is None:
            raise Talk2MError(
                "not logged in",
                fault=Fault(None, "NotLoggedIn", "not logged in",
                            "run `catchfree list` first, which logs the service in", ""))
        if peer.uid != owner.uid:
            raise Talk2MError(
                "uid %d holds this session (pid %d)" % (owner.uid, owner.pid),
                fault=Fault(None, "SessionHeld",
                            "uid %d holds this session (pid %d)" % (owner.uid, owner.pid),
                            "Talk2M allows one device per user, so a second person cannot "
                            "take it over. Ask them to disconnect, or use another Talk2M user.",
                            ""))
        return self._backend

    def _forget(self, password):
        """Drop one password from the scrub list, if it is still there.

        Caller must hold self._lock.
        """
        if password in self._secrets:
            self._secrets.remove(password)

    # -- methods

    def do_hello(self, params, peer):
        with self._lock:
            owner = self._owner
            backend = self._backend
        return {
            "version": __version__,
            "methods": list(METHODS),
            "owner": owner.uid if owner else None,
            "state": (backend.status() if backend else idle_status())["state"],
        }

    def do_login(self, params, peer):
        account = params.get("account")
        user = params.get("user")
        password = params.get("password")
        if not (account and user and password):
            raise Talk2MError("login needs account, user and password")
        with self._lock:
            if self._owner is not None and self._owner.uid != peer.uid:
                self._require_owner(peer)
            if self._authenticating:
                raise Talk2MError(
                    "another login is already in progress",
                    fault=Fault(None, "LoginInProgress",
                                "another login is already in progress",
                                "someone else is logging in right now; try again in "
                                "a moment", ""))
            self._authenticating = True
            self._secrets.append(password)
        try:
            try:
                with self._lock:
                    if self._backend is None:
                        self._backend = self._new_backend()
                        self._backend.subscribe(self._on_event)
                    backend = self._backend
                result = backend.login(account, user, password,
                                       sms_code=params.get("smsCode"),
                                       send_sms=bool(params.get("sendSms")))
            except Exception:
                with self._lock:
                    self._forget(password)
                raise
            with self._lock:
                if result.status == "ok":
                    # The password is already in _secrets from the start of this
                    # attempt; leave it there for do_logout to clear later. Each
                    # attempt only ever adds and removes its own password, so a
                    # concurrent attempt's entry (e.g. one still mid two-step) is
                    # never touched here.
                    self._owner = peer
                elif result.status != "two_step_required":
                    # Not reachable today -- LoginResult only ever returns "ok"
                    # or "two_step_required" -- kept so a future failure status
                    # can't strand a password in the scrub list forever.
                    self._forget(password)
                # "two_step_required" is neither success nor failure: nobody
                # owns the session yet, and the password stays in _secrets
                # because the client will resend this same password with an
                # smsCode on retry. Forgetting it here would leave that retry's
                # window unscrubbed for no reason.
        finally:
            with self._lock:
                self._authenticating = False
        return {"status": result.status, "fleet": result.fleet,
                "twoStep": result.two_step, "userId": result.user_id}

    def do_fleet(self, params, peer):
        return self._require_owner(peer).fleet()

    def do_connect(self, params, peer):
        backend = self._require_owner(peer)
        device = params.get("device")
        if device is None:
            raise Talk2MError("connect needs a device")
        return backend.connect(device)

    def do_disconnect(self, params, peer):
        self._require_owner(peer).disconnect()
        return {"state": State.IDLE}

    def do_status(self, params, peer):
        with self._lock:
            backend, owner = self._backend, self._owner
        status = backend.status() if backend else idle_status()
        if owner is not None and peer.uid != owner.uid:
            # A non-owner learns that a tunnel exists, not which customer site it
            # reaches; hello() tells them whose it is. Same nine keys either way --
            # every backend reports one status shape and front-ends rely on it.
            return dict(idle_status(), state=status["state"])
        return status

    def do_logs(self, params, peer):
        backend = self._require_owner(peer)
        limit = int(params.get("limit", 200))
        with self._lock:
            secrets = list(self._secrets)
        return [rpc.scrub(_event_frame(e), secrets) for e in backend.logs(limit)]

    def do_dump(self, params, peer):
        backend = self._require_owner(peer)
        return backend.dump(full=bool(params.get("full")),
                            include_config=bool(params.get("includeConfig")),
                            language=params.get("language", "en"))

    def do_logout(self, params, peer):
        backend = self._require_owner(peer)
        backend.logout()
        with self._lock:
            self._owner = None
            self._secrets = []
            # A subscription is authorized against one session (subscribe()
            # checks ownership once, at attach time), so it must not survive
            # this session ending -- otherwise a former owner who keeps the
            # connection open would go on receiving the next owner's stream.
            self._subscribers = []
        return {"state": State.IDLE}

    # -- idle reaper

    def reap_if_idle(self):
        """Log out an idle session.

        Three things stop the reaper, per the design: a live tunnel, a client that
        is still subscribed, and recent activity. A tunnel that someone is watching
        is not idle no matter how quiet the socket is.
        """
        with self._lock:
            backend, owner, watchers = self._backend, self._owner, len(self._subscribers)
        # This is a fast path, not a guarantee: the lock is released below,
        # across backend.status() and backend.logout(), and self._owner stays
        # set throughout that window, so the current owner can legitimately
        # call subscribe() (atomic since Fix in subscribe()) in the middle of
        # their own session being reaped. That subscriber is appended after
        # this snapshot and would survive teardown to receive the next
        # owner's events, which is why the teardown below clears them too.
        if backend is None or owner is None or watchers:
            return False
        if backend.status()["state"] != State.IDLE:
            return False
        if self._clock() - self._last_activity < self._idle_timeout:
            return False
        backend.logout()
        with self._lock:
            self._owner = None
            self._secrets = []
            # A subscription attached while the lock was released above (see
            # the comment at the top of this method) is authorized against
            # the session that just ended, not the next one, so it must not
            # survive -- otherwise it would go on receiving the next owner's
            # device names, VPN endpoints and LAN subnets.
            self._subscribers = []
        return True


def peer_credentials(sock):
    """(pid, uid, gid) of whoever is on the other end.

    SO_PEERCRED is the kernel's answer, not the client's claim, so it cannot be
    forged. Group membership on the socket is the authorization boundary; this is
    for telling the owner apart from everyone else, and for saying so in refusals.
    """
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return Peer(*struct.unpack("3i", raw))


class Handler(socketserver.StreamRequestHandler):
    """One connection: requests in on this thread, events out on another."""

    def handle(self):
        self._write_lock = threading.Lock()
        self._subscriber = None
        self._closing = False
        peer = peer_credentials(self.connection)
        service = self.server.service
        pump = None
        try:
            while True:
                # Bounded read: rpc.decode checks the cap, but only once the line
                # is already in memory. An unprivileged client sending an endless
                # line with no newline would make this root process buffer without
                # limit before that check ever ran.
                line = self.rfile.readline(rpc.MAX_LINE + 1)
                if not line:
                    break
                if len(line) > rpc.MAX_LINE:
                    self._send(rpc.fail(None, "BadFrame", "frame too large",
                                        "frames are one JSON object per line"))
                    break
                if not line.strip():
                    continue
                try:
                    request_id, method, params = rpc.decode_request(line)
                except rpc.FrameError as exc:
                    self._send(rpc.fail(None, "BadFrame", str(exc),
                                        "frames are one JSON object per line"))
                    continue
                if method == "subscribe":
                    try:
                        fresh = service.subscribe(peer)
                    except Talk2MError as exc:
                        fault = exc.fault
                        self._send(rpc.fail(request_id,
                                            fault.name if fault else "Error",
                                            str(exc),
                                            fault.hint if fault else ""))
                    except Exception as exc:  # never take the daemon down for one client
                        self._send(rpc.fail(request_id, "InternalError", str(exc), ""))
                    else:
                        # A subscription is authorized against one session; a
                        # client that was detached (its session ended) must be
                        # able to attach a fresh one rather than being stuck
                        # with a permanently empty subscriber slot.
                        stale, self._subscriber = self._subscriber, fresh
                        if stale is not None:
                            service.remove_subscriber(stale)
                        if pump is None:
                            pump = threading.Thread(target=self._pump,
                                                    name="catchfree-events", daemon=True)
                            pump.start()
                        self._send(rpc.ok(request_id, {"subscribed": True}))
                    continue
                try:
                    result = service.call(method, params, peer)
                except Talk2MError as exc:
                    fault = exc.fault
                    self._send(rpc.fail(request_id,
                                        fault.name if fault else "Error",
                                        str(exc),
                                        fault.hint if fault else ""))
                except Exception as exc:      # never take the daemon down for one client
                    self._send(rpc.fail(request_id, "InternalError", str(exc), ""))
                else:
                    self._send(rpc.ok(request_id, result))
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._closing = True
            if self._subscriber is not None:
                service.remove_subscriber(self._subscriber)

    def _send(self, frame):
        try:
            line = rpc.encode(frame)
        except (TypeError, ValueError) as exc:
            # Always answer. A client blocked on an id we never reply to is
            # worse to diagnose than an error frame.
            line = rpc.encode(rpc.fail(frame.get("id"), "InternalError",
                                       "could not encode the response: %s" % exc, ""))
        with self._write_lock:
            try:
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
            except (OSError, ValueError):
                pass

    def _pump(self):
        # Reads self._subscriber fresh each iteration rather than closing over
        # one instance, so it follows whatever the connection is currently
        # subscribed to (including "nothing", after a logout detaches it) and
        # picks up a replacement transparently if the client re-subscribes.
        while not self._closing:
            subscriber = self._subscriber
            if subscriber is None:
                time.sleep(0.2)
                continue
            payload = subscriber.get(timeout=0.2)
            if payload is not None:
                self._send(rpc.event(payload))


class DaemonServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, socket_path, service):
        self.service = service
        super().__init__(socket_path, Handler)


def serve(socket_path, service, group=None, mode=0o660):
    """Bind the socket and return the server, not yet serving.

    A stale socket from a crashed daemon would make bind fail, so it is removed
    first -- systemd's RuntimeDirectory normally does this for us, but not when the
    daemon is run by hand.
    """
    try:
        os.unlink(socket_path)
    except FileNotFoundError:
        pass
    previous_umask = os.umask(0o177)
    try:
        server = DaemonServer(socket_path, service)
    finally:
        os.umask(previous_umask)
    if group:
        try:
            os.chown(socket_path, -1, grp.getgrnam(group).gr_gid)
        except (KeyError, PermissionError) as exc:
            print("warning: could not set group %s on %s: %s" % (group, socket_path, exc),
                  file=sys.stderr)
    os.chmod(socket_path, mode)
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(prog="catchfreed",
                                     description="catchfree privileged service")
    parser.add_argument("--socket", default=os.environ.get("CATCHFREE_SOCKET", DEFAULT_SOCKET))
    parser.add_argument("--group", default=os.environ.get("CATCHFREE_GROUP", "catchfree"),
                        help="group allowed to use the socket")
    parser.add_argument("--server", default=os.environ.get("CATCHFREE_SERVER"),
                        help="Talk2M account server override")
    parser.add_argument("--idle-timeout", type=int, default=IDLE_TIMEOUT)
    args = parser.parse_args(argv)

    service = Service(backend_factory=lambda: DirectBackend(args.server),
                      idle_timeout=args.idle_timeout)
    server = serve(args.socket, service, group=args.group)
    reaper = threading.Thread(target=_reap_forever, args=(service,), daemon=True)
    reaper.start()
    print("catchfreed listening on %s" % args.socket, file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


def _reap_forever(service, interval=60):
    while True:
        time.sleep(interval)
        try:
            service.reap_if_idle()
        except Exception as exc:
            print("warning: idle reaper: %s" % exc, file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m unittest tests.test_daemon -v`
Expected: PASS. Report the count.

- [ ] **Step 5: Run the whole suite**

Run: `python3 -m unittest discover -s tests -t . -v`
Expected: every test passes, output pristine.

- [ ] **Step 6: Commit**

```bash
git add catchfree/daemon.py tests/test_daemon.py
git commit -m "Add the service state object: one backend, one owner, one lock

The daemon skins the Backend interface rather than reimplementing it, so the
whole thing is testable against FakeBackend with no root, no network and no
account. Event delivery drops its oldest entry when a client stops reading,
because that path runs on the thread draining openvpn's stdout.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: The socket server

**Files:**
- Modify: `catchfree/daemon.py` (append)
- Test: `tests/test_daemon_socket.py`

**Interfaces:**
- Consumes: Task 2's `Service`, `Peer`, `Subscriber`; `catchfree.rpc`.
- Produces: `peer_credentials(sock) -> Peer`; `Handler(socketserver.StreamRequestHandler)`;
  `DaemonServer(socket_path, service, group=None, mode=0o660)` with `.serve_forever()`,
  `.shutdown()`, `.server_close()`; `serve(socket_path, service, group=None) -> DaemonServer`
  (bound, not yet serving); `main(argv=None)` and the `python3 -m catchfree.daemon` entry point.

The socket is created at `socket_path`, chmod'ed to `mode`, and chgrp'ed to `group` when one is
given — best effort, since tests run unprivileged and cannot chgrp.

- [ ] **Step 1: Write the failing tests**

`tests/test_daemon_socket.py`:

```python
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

from catchfree import daemon, rpc
from catchfree.backend import FakeBackend

CREDS = {"account": "Acme", "user": "bob", "password": "hunter2"}


class SocketTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="catchfree-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "sock")
        self.service = daemon.Service(backend_factory=lambda: FakeBackend())
        self.server = daemon.serve(self.path, self.service)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)

    def client(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(self.path)
        self.addCleanup(sock.close)
        sock.settimeout(5)
        return sock.makefile("rw", buffering=1, encoding="utf-8", newline="\n")

    def send(self, fh, request_id, method, params=None):
        fh.write(rpc.encode(rpc.request(request_id, method, params)))
        fh.flush()
        while True:
            frame = rpc.decode(fh.readline())
            if "event" not in frame:
                return frame


class ProtocolTests(SocketTestCase):
    def test_hello_over_the_socket(self):
        fh = self.client()
        frame = self.send(fh, 1, "hello")
        self.assertTrue(frame["ok"])
        self.assertEqual(frame["id"], 1)
        self.assertIn("version", frame["result"])

    def test_ids_are_echoed(self):
        fh = self.client()
        self.assertEqual(self.send(fh, 42, "status")["id"], 42)

    def test_a_refusal_is_a_frame_not_a_dropped_connection(self):
        fh = self.client()
        frame = self.send(fh, 1, "connect", {"device": "MACHINE-042"})
        self.assertFalse(frame["ok"])
        self.assertIn("message", frame["error"])

    def test_garbage_gets_an_error_frame_and_the_connection_survives(self):
        fh = self.client()
        fh.write("{not json\n")
        fh.flush()
        frame = rpc.decode(fh.readline())
        self.assertFalse(frame["ok"])
        self.assertTrue(self.send(fh, 2, "hello")["ok"], "connection should still work")

    def test_two_clients_share_one_session(self):
        first, second = self.client(), self.client()
        self.assertTrue(self.send(first, 1, "login", CREDS)["ok"])
        self.assertTrue(self.send(second, 1, "fleet")["ok"])

    def test_an_oversized_frame_is_refused_without_buffering_it(self):
        fh = self.client()
        fh.write("x" * (rpc.MAX_LINE + 1000))
        fh.flush()
        frame = rpc.decode(fh.readline())
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["error"]["code"], "BadFrame")


class LifecycleOverSocketTests(SocketTestCase):
    def test_connect_and_disconnect(self):
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        self.assertTrue(self.send(fh, 2, "connect", {"device": "MACHINE-042"})["ok"])
        self.assertEqual(self.send(fh, 3, "status")["result"]["state"], "connected")
        self.assertTrue(self.send(fh, 4, "disconnect")["ok"])

    def test_a_client_disconnecting_does_not_tear_the_tunnel_down(self):
        # This is the whole point of the service.
        first = self.client()
        self.send(first, 1, "login", CREDS)
        self.send(first, 2, "connect", {"device": "MACHINE-042"})
        first.close()
        second = self.client()
        self.assertEqual(self.send(second, 1, "status")["result"]["state"], "connected")


class SubscribeTests(SocketTestCase):
    def test_events_stream_while_requests_still_work(self):
        from catchfree.session import STEPS
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        fh.write(rpc.encode(rpc.request(2, "subscribe")))
        fh.flush()
        self.assertTrue(rpc.decode(fh.readline())["ok"])
        fh.write(rpc.encode(rpc.request(3, "connect", {"device": "MACHINE-042"})))
        fh.flush()
        # Events and the response share one connection and are produced by two
        # threads, so a response may legitimately arrive before events the same
        # request caused. Read until both have shown up.
        seen, response = set(), None
        deadline = time.time() + 5
        while (response is None or not set(STEPS).issubset(seen)) and time.time() < deadline:
            frame = rpc.decode(fh.readline())
            if "event" in frame:
                seen.add(frame["event"]["step"])
            else:
                response = frame
        self.assertIsNotNone(response, "no response arrived")
        self.assertTrue(response["ok"])
        self.assertTrue(set(STEPS).issubset(seen), "missing steps: %s" % (set(STEPS) - seen))

    def test_a_subscriber_sees_events_caused_by_another_connection(self):
        # This is what the pump thread is for: the watching connection is idle
        # and the events it receives come from another connection's request.
        from catchfree.session import STEPS
        watcher = self.client()
        self.send(watcher, 1, "login", CREDS)
        watcher.write(rpc.encode(rpc.request(2, "subscribe")))
        watcher.flush()
        self.assertTrue(rpc.decode(watcher.readline())["ok"])
        actor = self.client()
        self.assertTrue(self.send(actor, 1, "connect", {"device": "MACHINE-042"})["ok"])
        seen = set()
        deadline = time.time() + 5
        while not set(STEPS).issubset(seen) and time.time() < deadline:
            frame = rpc.decode(watcher.readline())
            if "event" in frame:
                seen.add(frame["event"]["step"])
        self.assertTrue(set(STEPS).issubset(seen), "missing steps: %s" % (set(STEPS) - seen))

    def test_a_non_owner_cannot_subscribe(self):
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        # Pretend the session belongs to somebody else.
        self.service._owner = daemon.Peer(pid=1, uid=os.getuid() + 1, gid=0)
        frame = self.send(fh, 2, "subscribe")
        self.assertFalse(frame["ok"], "a non-owner must not get the event stream")
        self.assertTrue(self.send(fh, 3, "hello")["ok"], "connection should survive")

    def test_a_client_can_subscribe_again_after_the_session_ends(self):
        # Logging out detaches the subscription server-side; the same connection
        # must be able to attach a new one rather than silently receiving nothing.
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        self.assertTrue(self.send(fh, 2, "subscribe")["ok"])
        self.assertTrue(self.send(fh, 3, "logout")["ok"])
        self.send(fh, 4, "login", CREDS)
        self.assertTrue(self.send(fh, 5, "subscribe")["ok"], "could not re-attach")
        fh.write(rpc.encode(rpc.request(6, "connect", {"device": "MACHINE-042"})))
        fh.flush()
        from catchfree.session import STEPS
        seen, response = set(), None
        deadline = time.time() + 5
        while (response is None or not set(STEPS).issubset(seen)) and time.time() < deadline:
            frame = rpc.decode(fh.readline())
            if "event" in frame:
                seen.add(frame["event"]["step"])
            else:
                response = frame
        self.assertTrue(set(STEPS).issubset(seen), "the new subscription received nothing")


class ErrorHandlingTests(SocketTestCase):
    def test_an_unencodable_result_still_answers(self):
        # Never leave a client blocked on an id that gets no reply.
        fh = self.client()
        self.send(fh, 1, "login", CREDS)
        original = self.service.do_status
        self.service.do_status = lambda params, peer: {"bad": object()}
        try:
            frame = self.send(fh, 2, "status")
        finally:
            self.service.do_status = original
        self.assertFalse(frame["ok"])
        self.assertEqual(frame["error"]["code"], "InternalError")


class PermissionTests(SocketTestCase):
    def test_the_socket_is_not_world_writable(self):
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode & 0o007, 0, "mode is %o" % mode)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_daemon_socket -v`
Expected: FAIL — `AttributeError: module 'catchfree.daemon' has no attribute 'serve'`

- [ ] **Step 3: Append the server to `catchfree/daemon.py`**

Add `import argparse`, `import grp`, `import os`, `import socket`, `import socketserver`,
`import struct`, `import sys` to the imports, then:

```python
def peer_credentials(sock):
    """(pid, uid, gid) of whoever is on the other end.

    SO_PEERCRED is the kernel's answer, not the client's claim, so it cannot be
    forged. Group membership on the socket is the authorization boundary; this is
    for telling the owner apart from everyone else, and for saying so in refusals.
    """
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return Peer(*struct.unpack("3i", raw))


class Handler(socketserver.StreamRequestHandler):
    """One connection: requests in on this thread, events out on another."""

    def handle(self):
        self._write_lock = threading.Lock()
        self._subscriber = None
        self._closing = False
        peer = peer_credentials(self.connection)
        service = self.server.service
        pump = None
        try:
            while True:
                # Bounded read: rpc.decode checks the cap, but only once the line
                # is already in memory. An unprivileged client sending an endless
                # line with no newline would make this root process buffer without
                # limit before that check ever ran.
                line = self.rfile.readline(rpc.MAX_LINE + 1)
                if not line:
                    break
                if len(line) > rpc.MAX_LINE:
                    self._send(rpc.fail(None, "BadFrame", "frame too large",
                                        "frames are one JSON object per line"))
                    break
                if not line.strip():
                    continue
                try:
                    request_id, method, params = rpc.decode_request(line)
                except rpc.FrameError as exc:
                    self._send(rpc.fail(None, "BadFrame", str(exc),
                                        "frames are one JSON object per line"))
                    continue
                if method == "subscribe":
                    try:
                        fresh = service.subscribe(peer)
                    except Talk2MError as exc:
                        fault = exc.fault
                        self._send(rpc.fail(request_id,
                                            fault.name if fault else "Error",
                                            str(exc),
                                            fault.hint if fault else ""))
                    except Exception as exc:  # never take the daemon down for one client
                        self._send(rpc.fail(request_id, "InternalError", str(exc), ""))
                    else:
                        # A subscription is authorized against one session; a
                        # client that was detached (its session ended) must be
                        # able to attach a fresh one rather than being stuck
                        # with a permanently empty subscriber slot.
                        stale, self._subscriber = self._subscriber, fresh
                        if stale is not None:
                            service.remove_subscriber(stale)
                        if pump is None:
                            pump = threading.Thread(target=self._pump,
                                                    name="catchfree-events", daemon=True)
                            pump.start()
                        self._send(rpc.ok(request_id, {"subscribed": True}))
                    continue
                try:
                    result = service.call(method, params, peer)
                except Talk2MError as exc:
                    fault = exc.fault
                    self._send(rpc.fail(request_id,
                                        fault.name if fault else "Error",
                                        str(exc),
                                        fault.hint if fault else ""))
                except Exception as exc:      # never take the daemon down for one client
                    self._send(rpc.fail(request_id, "InternalError", str(exc), ""))
                else:
                    self._send(rpc.ok(request_id, result))
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._closing = True
            if self._subscriber is not None:
                service.remove_subscriber(self._subscriber)

    def _send(self, frame):
        try:
            line = rpc.encode(frame)
        except (TypeError, ValueError) as exc:
            # Always answer. A client blocked on an id we never reply to is
            # worse to diagnose than an error frame.
            line = rpc.encode(rpc.fail(frame.get("id"), "InternalError",
                                       "could not encode the response: %s" % exc, ""))
        with self._write_lock:
            try:
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
            except (OSError, ValueError):
                pass

    def _pump(self):
        # Reads self._subscriber fresh each iteration rather than closing over
        # one instance, so it follows whatever the connection is currently
        # subscribed to (including "nothing", after a logout detaches it) and
        # picks up a replacement transparently if the client re-subscribes.
        while not self._closing:
            subscriber = self._subscriber
            if subscriber is None:
                time.sleep(0.2)
                continue
            payload = subscriber.get(timeout=0.2)
            if payload is not None:
                self._send(rpc.event(payload))


class DaemonServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, socket_path, service):
        self.service = service
        super().__init__(socket_path, Handler)


def serve(socket_path, service, group=None, mode=0o660):
    """Bind the socket and return the server, not yet serving.

    A stale socket from a crashed daemon would make bind fail, so it is removed
    first -- systemd's RuntimeDirectory normally does this for us, but not when the
    daemon is run by hand.
    """
    try:
        os.unlink(socket_path)
    except FileNotFoundError:
        pass
    previous_umask = os.umask(0o177)
    try:
        server = DaemonServer(socket_path, service)
    finally:
        os.umask(previous_umask)
    if group:
        try:
            os.chown(socket_path, -1, grp.getgrnam(group).gr_gid)
        except (KeyError, PermissionError) as exc:
            print("warning: could not set group %s on %s: %s" % (group, socket_path, exc),
                  file=sys.stderr)
    os.chmod(socket_path, mode)
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(prog="catchfreed",
                                     description="catchfree privileged service")
    parser.add_argument("--socket", default=os.environ.get("CATCHFREE_SOCKET", DEFAULT_SOCKET))
    parser.add_argument("--group", default=os.environ.get("CATCHFREE_GROUP", "catchfree"),
                        help="group allowed to use the socket")
    parser.add_argument("--server", default=os.environ.get("CATCHFREE_SERVER"),
                        help="Talk2M account server override")
    parser.add_argument("--idle-timeout", type=int, default=IDLE_TIMEOUT)
    args = parser.parse_args(argv)

    service = Service(backend_factory=lambda: DirectBackend(args.server),
                      idle_timeout=args.idle_timeout)
    server = serve(args.socket, service, group=args.group)
    reaper = threading.Thread(target=_reap_forever, args=(service,), daemon=True)
    reaper.start()
    print("catchfreed listening on %s" % args.socket, file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


def _reap_forever(service, interval=60):
    while True:
        time.sleep(interval)
        try:
            service.reap_if_idle()
        except Exception as exc:
            print("warning: idle reaper: %s" % exc, file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m unittest tests.test_daemon_socket -v`
Expected: PASS. Report the count. Run the module three times and confirm stability — these tests use
real sockets and threads.

- [ ] **Step 5: Commit**

```bash
git add catchfree/daemon.py tests/test_daemon_socket.py
git commit -m "Serve the service over a Unix socket

Requests are read on the connection's thread and events are written from a
second one, so a subscribed client can still issue requests. A malformed
frame gets an error frame rather than a dropped connection, and one client's
exception never takes the daemon down.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: ServiceBackend

**Files:**
- Create: `catchfree/service.py`
- Test: `tests/test_service_backend.py`

**Interfaces:**
- Consumes: `catchfree.rpc`, `catchfree.backend.Backend`/`LoginResult`/`LOG_LIMIT`,
  `catchfree.errors.Fault`/`Talk2MError`, `catchfree.session.Event`, `catchfree.daemon.DEFAULT_SOCKET`.
- Produces: `ServiceBackend(socket_path=DEFAULT_SOCKET, timeout=90.0)` implementing all nine `Backend`
  methods; `service_available(socket_path=DEFAULT_SOCKET) -> bool`.

The decisive test is parity: driving `FakeBackend` *through* a real socket must behave the same as
driving it directly. That is the same shape as phase 1's fake/real status-parity test, and it is what
stops the two implementations drifting.

- [ ] **Step 1: Write the failing tests**

`tests/test_service_backend.py`:

```python
import os
import shutil
import socket
import tempfile
import threading
import unittest

from catchfree import daemon
from catchfree.backend import FakeBackend, idle_status
from catchfree.errors import Talk2MError
from catchfree.service import ServiceBackend, service_available


class ServiceBackendTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="catchfree-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "sock")
        self.service = daemon.Service(backend_factory=lambda: FakeBackend())
        self.server = daemon.serve(self.path, self.service)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.backend = ServiceBackend(self.path)
        self.addCleanup(self.backend.close)


class ParityTests(ServiceBackendTestCase):
    def test_login_matches_a_direct_fake(self):
        result = self.backend.login("Acme", "bob", "hunter2")
        direct = FakeBackend().login("Acme", "bob", "hunter2")
        self.assertEqual(result.status, direct.status)
        self.assertEqual([r["name"] for r in result.fleet],
                         [r["name"] for r in direct.fleet])

    def test_fleet_rows_have_the_same_keys_as_a_direct_fake(self):
        self.backend.login("Acme", "bob", "hunter2")
        direct = FakeBackend()
        direct.login("Acme", "bob", "hunter2")
        self.assertEqual(sorted(self.backend.fleet()[0]), sorted(direct.fleet()[0]))

    def test_status_keys_match_idle_status_in_every_state(self):
        self.assertEqual(set(self.backend.status()), set(idle_status()))
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(set(self.backend.status()), set(idle_status()))
        self.backend.connect("MACHINE-042")
        self.assertEqual(set(self.backend.status()), set(idle_status()))

    def test_connect_accepts_a_name_or_an_id(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(self.backend.connect("MACHINE-042")["device"]["id"], 1)
        self.backend.disconnect()
        self.assertEqual(self.backend.connect(1)["device"]["id"], 1)


class ErrorTests(ServiceBackendTestCase):
    def test_a_refusal_becomes_a_talk2m_error_with_its_hint(self):
        with self.assertRaises(Talk2MError) as caught:
            self.backend.connect("MACHINE-042")       # not logged in
        self.assertTrue(caught.exception.fault, "the hint must survive the wire")
        self.assertTrue(caught.exception.fault.hint)

    def test_a_missing_socket_says_what_to_do(self):
        backend = ServiceBackend(os.path.join(self.dir, "nope"))
        with self.assertRaises(Talk2MError) as caught:
            backend.status()
        self.assertIn("not running", str(caught.exception))
        self.assertIn("systemctl", caught.exception.fault.hint)


class EventTests(ServiceBackendTestCase):
    def test_subscribers_receive_the_five_steps(self):
        from catchfree.session import STEPS
        seen = []
        self.backend.subscribe(seen.append)
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        self.backend.wait_for_events(len(STEPS) * 2, timeout=5)
        self.assertTrue(set(STEPS).issubset({e.step for e in seen}))

    def test_events_are_Event_instances_not_dicts(self):
        from catchfree.session import Event
        seen = []
        self.backend.subscribe(seen.append)
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        self.backend.wait_for_events(1, timeout=5)
        self.assertIsInstance(seen[0], Event)

    def test_logs_come_back_as_events(self):
        from catchfree.session import Event
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        entries = self.backend.logs()
        self.assertTrue(entries)
        self.assertIsInstance(entries[0], Event)


class DumpTests(ServiceBackendTestCase):
    def test_dump_crosses_the_socket_and_stays_redacted(self):
        # Phase 1's whole-branch review found nothing crossing
        # cmd_dump -> Backend.dump -> collect. The socket adds a third hop.
        self.backend.login("Acme", "bob", "hunter2")
        out = self.backend.dump(full=False)
        self.assertIn("meta", out)
        self.assertNotIn("BEGIN PRIVATE KEY", repr(out))
        self.assertNotIn("hunter2", repr(out))


class AvailabilityTests(ServiceBackendTestCase):
    def test_available_when_the_socket_answers(self):
        self.assertTrue(service_available(self.path))

    def test_not_available_when_the_socket_is_absent(self):
        self.assertFalse(service_available(os.path.join(self.dir, "nope")))


class ReconnectionTests(ServiceBackendTestCase):
    def _sever(self):
        """Simulate the daemon dying out from under an established connection.

        self.server.shutdown() + self.server.server_close() alone do *not* do
        this: DaemonServer sets daemon_threads = True, and
        ThreadingMixIn.server_close() only joins (and never otherwise touches)
        threads whose `daemon` flag is False -- confirmed against the stdlib
        source and empirically. So an already-accepted connection's handler
        thread keeps right on serving requests after the server object is
        "closed". Shutting down the socket the client is actually holding is
        what reproduces "the daemon is gone" the way ServiceBackend would
        really observe it: the next write raises a raw BrokenPipeError, same
        as review found against a real daemon killed with SIGKILL.
        """
        self.server.shutdown()
        self.server.server_close()
        self.backend._sock.shutdown(socket.SHUT_RDWR)

    def test_a_restarted_daemon_gives_a_talk2m_error_not_a_socket_error(self):
        # The whole seam depends on failures arriving as Talk2MError with a hint.
        self.backend.login("Acme", "bob", "hunter2")
        self._sever()
        with self.assertRaises(Talk2MError) as caught:
            self.backend.status()
        self.assertTrue(caught.exception.fault, "the failure should carry a hint")

    def test_it_reconnects_to_a_daemon_that_came_back(self):
        self.backend.login("Acme", "bob", "hunter2")
        self._sever()
        try:
            self.backend.status()
        except Talk2MError:
            pass
        # A fresh daemon on the same socket path, as a restart would be.
        self.service = daemon.Service(backend_factory=lambda: FakeBackend())
        self.server = daemon.serve(self.path, self.service)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.assertEqual(self.backend.status()["state"], "idle")

    def test_a_failed_write_does_not_leak_a_pending_slot(self):
        self.backend.login("Acme", "bob", "hunter2")
        self._sever()
        for _ in range(3):
            try:
                self.backend.status()
            except Talk2MError:
                pass
        self.assertEqual(self.backend._pending, {},
                         "a failed call left its slot behind")

    def test_a_reconnection_re_attaches_the_event_stream(self):
        from catchfree.session import STEPS
        seen = []
        self.backend.subscribe(seen.append)
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        # Each step emits both a "start" and an "ok"/"fail" event, so a
        # successful connect is len(STEPS) * 2 events, matching
        # EventTests.test_subscribers_receive_the_five_steps. Draining all of
        # them (not just len(STEPS)) matters here: wait_for_events counts
        # semaphore releases, and leftover releases from this first batch
        # would let the second wait below return before any new event from
        # the reconnected stream has actually arrived.
        self.backend.wait_for_events(len(STEPS) * 2, timeout=5)
        self.assertTrue(seen, "no events before the reconnection")
        before = len(seen)
        self.backend._drop_connection()
        self.backend.login("Acme", "bob", "hunter2")
        # _drop_connection only tears down the client's socket -- the daemon
        # (and the FakeBackend behind it) is not actually restarted here, so
        # it still thinks MACHINE-042 is connected from above. A real daemon
        # restart would reset that state for free; here disconnect() stands
        # in for it so the second connect() below is exercising the
        # reconnect-and-resubscribe path, not tripping over stale state.
        self.backend.disconnect()
        self.backend.connect("MACHINE-042")
        self.backend.wait_for_events(len(STEPS) * 2, timeout=5)
        self.assertGreater(len(seen), before,
                           "the stream went silent after reconnecting")


class ConcurrencyTests(ServiceBackendTestCase):
    def test_concurrent_first_calls_build_exactly_one_connection(self):
        # Two threads racing through _ensure must not each build a socket and a
        # reader thread, orphaning one.
        import threading
        backends = []
        errors = []

        def hammer():
            try:
                self.backend.status()
            except Exception as exc:      # noqa: BLE001 - recorded, asserted below
                errors.append(exc)

        threads = [threading.Thread(target=hammer, daemon=True) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])
        readers = [t for t in threading.enumerate() if t.name == "catchfree-rpc"]
        self.assertLessEqual(len(readers), 1, "more than one reader thread was built")

    def test_a_reconnect_race_leaves_one_usable_connection(self):
        self.backend.login("Acme", "bob", "hunter2")
        import threading
        self.backend._drop_connection()
        errors = []

        def hammer():
            try:
                self.backend.status()
            except Exception as exc:      # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=hammer, daemon=True) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(self.backend.status()["state"], "idle")
        readers = [t for t in threading.enumerate() if t.name == "catchfree-rpc"]
        self.assertLessEqual(len(readers), 1, "the race left extra reader threads")


class TunnelSurvivalTests(ServiceBackendTestCase):
    def test_the_tunnel_outlives_the_client(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        self.backend.close()
        other = ServiceBackend(self.path)
        self.addCleanup(other.close)
        self.assertEqual(other.status()["state"], "connected")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_service_backend -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.service'`

- [ ] **Step 3: Write `catchfree/service.py`**

```python
"""ServiceBackend: the Backend interface, spoken over the daemon's socket.

The CLI and the GUI cannot tell this apart from DirectBackend, which is the point
of the seam. One socket carries both request/response and the event stream, so a
reader thread demultiplexes: frames with an id belong to a waiting caller, frames
with an event belong to the subscribers.
"""

import itertools
import socket
import sys
import threading

from . import rpc
from .backend import Backend, LoginResult
from .daemon import DEFAULT_SOCKET
from .errors import Fault, Talk2MError
from .session import Event


def _service_error(message, hint):
    return Talk2MError(message, fault=Fault(None, "ServiceUnavailable", message, hint, ""))


def service_available(socket_path=DEFAULT_SOCKET):
    """True when something is listening and willing to talk to us."""
    try:
        # A context manager, so a failed connect() still closes the socket
        # instead of leaking the fd.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect(socket_path)
        return True
    except OSError:
        return False


class _Slot:
    """One in-flight request, waiting for its answer."""

    def __init__(self):
        self.ready = threading.Event()
        self.frame = None

    def set(self, frame):
        self.frame = frame
        self.ready.set()

    def wait(self, timeout):
        return self.frame if self.ready.wait(timeout) else None


class ServiceBackend(Backend):
    def __init__(self, socket_path=DEFAULT_SOCKET, timeout=90.0):
        self._path = socket_path
        self._timeout = timeout
        self._sock = None
        self._rfile = None
        self._wfile = None
        # One reentrant lock covers both writes and connection lifecycle
        # (connect and disconnect). Two locks -- one for writes, one for
        # lifecycle -- would need a documented acquisition order between them,
        # and someone would eventually get it backwards; a single lock has no
        # ordering to get wrong.
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._pending = {}
        self._subscribers = []
        self._arrived = threading.Semaphore(0)
        self._resubscribe = False
        self._had_connection = False
        self._reader_error = None

    # -- connection

    def _ensure(self):
        """Build a connection if there isn't one already.

        Guarded start to finish by `_lock`: the "is there one?" check and the
        connect that follows it must be one atomic step, or two threads
        racing in here can each decide there is no connection and each build
        one, orphaning whichever socket and reader thread loses.
        """
        with self._lock:
            if self._sock is not None:
                return
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(self._path)
            except FileNotFoundError:
                sock.close()
                raise _service_error(
                    "the catchfree service is not running",
                    "start it with `sudo systemctl start catchfreed`, or use "
                    "`--backend direct` (which needs root)") from None
            except PermissionError:
                sock.close()
                raise _service_error(
                    "not allowed to talk to the catchfree service",
                    "add yourself to the catchfree group: `sudo usermod -aG catchfree $USER`, "
                    "then log out and back in") from None
            except OSError as exc:
                sock.close()
                raise _service_error("cannot reach the catchfree service: %s" % exc,
                                     "check that catchfreed is running") from None
            self._sock = sock
            self._rfile = sock.makefile("r", encoding="utf-8", newline="\n")
            self._wfile = sock.makefile("w", encoding="utf-8", newline="\n")
            self._reader_error = None
            # A reconnection has no subscription on the daemon even though this
            # object still holds the callbacks, so the next _call must re-attach
            # the stream -- otherwise a front-end that subscribed keeps its
            # callbacks and silently stops receiving anything. Only a rebuild
            # needs this: subscribe() appends its callback before calling
            # _ensure(), so the very first connection would otherwise also set
            # this and cost the next _call() a pointless extra subscribe RPC.
            if self._had_connection and self._subscribers:
                self._resubscribe = True
            self._had_connection = True
            # Passed in rather than read back off self._rfile inside the thread:
            # a close() racing this reader between two loop iterations (i.e. not
            # blocked inside readline() at the moment of shutdown) must not have
            # it pick up whatever self._rfile has become by then -- None, or a
            # later reconnection's file. Binding it once here ties this thread to
            # the one file object it was actually built to read.
            threading.Thread(target=self._read_forever, args=(self._rfile,),
                             name="catchfree-rpc", daemon=True).start()

    def _drop_connection(self):
        """Tear down a dead connection so the next _ensure() rebuilds one.

        Guarded start to finish by `_lock`, the same lock `_ensure()` takes,
        so a teardown here and a rebuild there can never interleave. The
        handles are snapshotted into locals before the attributes are
        cleared, and everything below closes those locals, not `self._sock`
        et al. -- so this always tears down the connection this call was
        asked to tear down, never one another thread has since built.

        Shutdown before close: the reader thread is almost always blocked in a
        read on _rfile, and closing that buffered object out from under it
        would block this call until the read unblocks on its own -- which
        without traffic is never. Shutdown operates on the socket itself, so
        it reliably makes that blocked read return end-of-file instead. Every
        step here tolerates the connection already being half (or fully) dead.
        """
        with self._lock:
            sock, rfile, wfile = self._sock, self._rfile, self._wfile
            self._sock = None
            self._rfile = None
            self._wfile = None
            try:
                sock and sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            for handle in (rfile, wfile):
                try:
                    handle and handle.close()
                except (OSError, ValueError):
                    pass
            try:
                sock and sock.close()
            except OSError:
                pass

    def _read_forever(self, rfile):
        try:
            while True:
                line = rfile.readline(rpc.MAX_LINE + 1)
                if not line:
                    break
                if len(line) > rpc.MAX_LINE:
                    self._reader_error = "the service sent a frame larger than the protocol allows"
                    break
                try:
                    frame = rpc.decode(line)
                except rpc.FrameError:
                    continue
                if "event" in frame:
                    self._dispatch_event(frame["event"])
                else:
                    slot = self._pending.pop(frame.get("id"), None)
                    if slot is not None:
                        slot.set(frame)
        except (OSError, ValueError):
            pass
        finally:
            for slot in list(self._pending.values()):
                slot.set(None)

    def _dispatch_event(self, payload):
        event = Event(payload.get("step", ""), payload.get("status", ""),
                      payload.get("message", ""), payload.get("detail", ""))
        for callback in list(self._subscribers):
            try:
                callback(event)
            except Exception:
                pass          # a front-end that raises must not kill the reader
        self._arrived.release()

    def _call(self, method, params=None):
        self._ensure()
        if self._resubscribe and method != "subscribe":
            self._resubscribe = False
            try:
                self._call("subscribe")
            except Talk2MError as exc:
                # Not the owner yet is routine; connect() subscribes again.
                if not (exc.fault and exc.fault.name == "NotLoggedIn"):
                    raise
        request_id = next(self._ids)
        slot = _Slot()
        self._pending[request_id] = slot
        # The write and a failed write's teardown share one critical section.
        # _drop_connection() takes _lock itself; since it is reentrant, that
        # nested acquisition from inside this one is safe rather than a
        # deadlock. The wait below is deliberately outside this block: it can
        # take up to _timeout, and holding the lock across it would serialize
        # every concurrent request behind whichever one is slowest to answer.
        with self._lock:
            try:
                self._wfile.write(rpc.encode(rpc.request(request_id, method, params)))
                self._wfile.flush()
            except (OSError, ValueError) as exc:
                self._pending.pop(request_id, None)
                self._drop_connection()
                raise _service_error("lost the connection to the catchfree service: %s" % exc,
                                     "it may have restarted -- try again") from None
        frame = slot.wait(self._timeout)
        if frame is None:
            self._pending.pop(request_id, None)
            if self._reader_error:
                message = self._reader_error
                hint = ("that frame was too large for the protocol's line limit -- "
                        "this points at a version mismatch between the client and "
                        "catchfreed, not an unhealthy service")
            else:
                message = "the catchfree service did not answer"
                hint = "check `systemctl status catchfreed` and its journal"
            raise _service_error(message, hint)
        if not frame.get("ok"):
            error = frame.get("error") or {}
            message = error.get("message", "the service refused the request")
            raise Talk2MError(message, fault=Fault(None, error.get("code", "Error"),
                                                   message, error.get("hint", ""), ""))
        return frame.get("result")

    def close(self):
        # _drop_connection() takes _lock itself now, so a concurrent in-flight
        # _call cannot have _wfile pulled out from under its write and turn
        # that into a raw "I/O operation on closed file".
        self._drop_connection()

    def wait_for_events(self, count, timeout=5.0):
        """Block until count events have arrived, or timeout. For tests and the CLI."""
        for _ in range(count):
            if not self._arrived.acquire(timeout=timeout):
                return False
        return True

    # -- Backend

    def login(self, account, user, password, sms_code=None, send_sms=False):
        result = self._call("login", {"account": account, "user": user, "password": password,
                                      "smsCode": sms_code, "sendSms": bool(send_sms)})
        return LoginResult(result["status"], result.get("fleet") or [],
                           result.get("twoStep"), result.get("userId"))

    def fleet(self):
        return self._call("fleet")

    def connect(self, device_id):
        self._call("subscribe")
        return self._call("connect", {"device": device_id})

    def disconnect(self):
        self._call("disconnect")

    def status(self):
        return self._call("status")

    def logs(self, limit=200):
        return [Event(e.get("step", ""), e.get("status", ""),
                      e.get("message", ""), e.get("detail", ""))
                for e in self._call("logs", {"limit": limit})]

    def subscribe(self, callback):
        # The callback is registered locally no matter what. A front-end is
        # entitled to call this before login -- the daemon's subscribe is
        # owner-only, so that attempt fails with NotLoggedIn, and that failure
        # is routine here: connect() issues its own subscribe once a session
        # exists, which is what actually turns the stream on. Any other
        # refusal (a session someone else holds, say) is not routine and
        # surfaces.
        self._subscribers.append(callback)
        self._ensure()
        try:
            self._call("subscribe")
        except Talk2MError as exc:
            if not (exc.fault and exc.fault.name == "NotLoggedIn"):
                raise

    def dump(self, **kwargs):
        return self._call("dump", {"full": bool(kwargs.get("full")),
                                   "includeConfig": bool(kwargs.get("include_config")),
                                   "language": kwargs.get("language", "en")})

    def logout(self):
        # Best effort, and narrow on purpose -- the same rule the human chose for
        # Talk2M.logout in phase 1. A session that is already gone is routine; a
        # service refusing for any other reason is worth seeing.
        try:
            self._call("logout")
        except Talk2MError as exc:
            name = exc.fault.name if exc.fault else ""
            if name not in ("NotLoggedIn", "ServiceUnavailable"):
                print("warning: logout failed: %s" % exc, file=sys.stderr)
        finally:
            self.close()
```

- [ ] **Step 4: Run to verify they pass**

Run: `python3 -m unittest tests.test_service_backend -v`
Expected: PASS. Report the count. Run the module three times — it uses real sockets and threads.

- [ ] **Step 5: Commit**

```bash
git add catchfree/service.py tests/test_service_backend.py
git commit -m "Add ServiceBackend, the Backend interface over the socket

One socket carries requests and the event stream, so a reader thread
demultiplexes by frame shape. A connection failure raises with a hint the
CLI already knows how to print: start the service, or join the group.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: The CLI learns about the service

**Files:**
- Modify: `catchfree/cli.py`
- Test: `tests/test_cli.py` (extend)

**Interfaces:**
- Consumes: `catchfree.service.ServiceBackend`/`service_available`, `catchfree.daemon.DEFAULT_SOCKET`.
- Produces: `--backend {auto,service,direct,fake}`; `--socket PATH`; `make_backend(name, server,
  socket_path=DEFAULT_SOCKET) -> Backend` with `auto` resolving to service when one is reachable and
  direct otherwise.

**Behaviour to preserve:** every existing subcommand, flag, the `list` column layout, `dump`'s JSON on
stdout, `connect`'s readiness line on stdout, and exit codes 0/1/2.

**New behaviour:** `connect` no longer requires root when the backend is `service` or `fake`. Forcing
`--backend direct` while a service is running warns, because a second `Talk2M` login on the same
account is explicitly untested — the design flags it as a risk against a live session quota.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_cli.py`:

```python
class BackendSelectionTests(unittest.TestCase):
    def test_auto_uses_the_service_when_one_is_reachable(self):
        with mock.patch.object(cli, "service_available", return_value=True), \
             mock.patch.object(cli, "ServiceBackend") as service:
            backend = cli.make_backend("auto", None, "/run/catchfree/sock")
        service.assert_called_once_with("/run/catchfree/sock")
        self.assertIs(backend, service.return_value)

    def test_auto_falls_back_to_direct_when_no_service(self):
        from catchfree.backend import DirectBackend
        with mock.patch.object(cli, "service_available", return_value=False):
            self.assertIsInstance(cli.make_backend("auto", None, "/nope"), DirectBackend)

    def test_service_is_not_silently_downgraded(self):
        # Asking for the service and getting root-requiring direct instead would be
        # a surprising escalation.
        with mock.patch.object(cli, "service_available", return_value=False), \
             mock.patch.object(cli, "ServiceBackend") as service:
            cli.make_backend("service", None, "/nope")
        service.assert_called_once_with("/nope")

    def test_forcing_direct_while_a_service_runs_warns(self):
        # Two concurrent Talk2M logins on one account is untested against a live
        # session quota; it must not happen silently.
        err = io.StringIO()
        with mock.patch.object(cli, "service_available", return_value=True), \
             redirect_stderr(err):
            cli.make_backend("direct", None, "/run/catchfree/sock")
        self.assertIn("warning", err.getvalue())
        self.assertIn("second", err.getvalue().lower())

    def test_fake_never_consults_the_socket(self):
        with mock.patch.object(cli, "service_available",
                               side_effect=AssertionError("should not be called")):
            cli.make_backend("fake", None, "/run/catchfree/sock")


class RootRequirementTests(unittest.TestCase):
    def _connect_args(self, backend):
        return ["--backend", backend, "--account", "A", "--user", "u",
                "--password", "p", "connect", "MACHINE-042"]

    def test_connect_through_the_service_does_not_need_root(self):
        with mock.patch.object(cli, "is_admin", return_value=False), \
             mock.patch.object(cli, "make_backend", return_value=DroppingBackend()), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(self._connect_args("service"))
        self.assertEqual(code, 1, "should reach the tunnel, not the root check")

    def test_connect_direct_still_needs_root(self):
        with mock.patch.object(cli, "is_admin", return_value=False), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                cli.main(self._connect_args("direct"))
        self.assertEqual(caught.exception.code, 2)
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_cli -v`
Expected: FAIL — `AttributeError: module 'catchfree.cli' has no attribute 'service_available'`

- [ ] **Step 3: Change `catchfree/cli.py`**

Add to the imports:

```python
from .daemon import DEFAULT_SOCKET
from .service import ServiceBackend, service_available
```

Replace `make_backend`:

```python
def make_backend(name, server, socket_path=DEFAULT_SOCKET):
    """Pick a backend.

    auto prefers the service, because it does not need root and its tunnel
    outlives this process. It falls back to direct so a bare box with no service
    installed still works.
    """
    if name == "fake":
        return FakeBackend()
    if name == "service":
        return ServiceBackend(socket_path)
    if name == "auto":
        return ServiceBackend(socket_path) if service_available(socket_path) \
            else DirectBackend(server)
    if service_available(socket_path):
        # Talk2M has never been tested with two concurrent logins on one account,
        # and the account has a session quota. Going behind the service's back is
        # a deliberate act, not a default.
        print("warning: the catchfree service is running, but --backend direct was\n"
              "         asked for. This opens a second Talk2M session on the same\n"
              "         account, which is untested against the session quota.",
              file=sys.stderr)
    return DirectBackend(server)
```

In `build_parser`, replace the `--backend` argument and add `--socket`:

```python
    parser.add_argument("--backend", choices=("auto", "service", "direct", "fake"),
                        default=os.environ.get("CATCHFREE_BACKEND", "auto"),
                        help="auto prefers the service, falls back to direct")
    parser.add_argument("--socket", default=os.environ.get("CATCHFREE_SOCKET", DEFAULT_SOCKET),
                        help="path to the service socket (default %s)" % DEFAULT_SOCKET)
```

In `main`, pass the socket path through and relax the root check:

```python
    if args.cmd == "connect" and args.backend == "direct" and not is_admin():
        parser.error("connect needs %s (TAP device and routes), or a running service"
                     % ("an elevated shell (Run as Administrator)" if IS_WINDOWS else "root"))
    if args.cmd == "connect" and args.backend == "auto" \
            and not service_available(args.socket) and not is_admin():
        parser.error("connect needs root, or the catchfree service running.\n"
                     "       start it: sudo systemctl start catchfreed")

    backend = make_backend(args.backend, args.server or ACCOUNT_SERVER, args.socket)
```

- [ ] **Step 4: Run the tests**

Run: `python3 -m unittest tests.test_cli -v` then the whole suite.
Expected: every test passes. Report the counts.

- [ ] **Step 5: Manual check against a hand-run daemon**

In one terminal, with no root:

```bash
CATCHFREE_SOCKET=/tmp/cf.sock python3 -m catchfree.daemon --socket /tmp/cf.sock --group ""
```

In another:

```bash
CATCHFREE_BACKEND=fake CATCHFREE_ACCOUNT=A CATCHFREE_USER=u CATCHFREE_PASSWORD=p \
  ./catchfree.py --socket /tmp/cf.sock --backend service list
```

The daemon wraps `DirectBackend` in production, so this check confirms the socket path end to end but
will try a real login. **Do not point it at production Talk2M.** Instead confirm the plumbing with the
daemon's own error frame: run the client against a daemon started with `--server nonexistent.invalid`
and confirm the CLI prints a translated error with a hint rather than a traceback. Report what it
printed.

- [ ] **Step 6: Commit**

```bash
git add catchfree/cli.py tests/test_cli.py
git commit -m "Teach the CLI to prefer the service

auto uses the service when one is reachable and falls back to direct, so a
bare box still works. connect no longer demands root when it is not going to
open the tunnel itself. Forcing direct while a service runs warns, because a
second Talk2M login on one account is untested against the session quota.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: systemd integration and documentation

**Files:**
- Create: `packaging/catchfreed.service`
- Modify: `catchfree/daemon.py` (sd_notify)
- Modify: `README.md`, `CLAUDE.md`
- Test: `tests/test_daemon.py` (extend)

**Interfaces:**
- Produces: `sd_notify(message) -> bool` in `catchfree/daemon.py`, called with `"READY=1"` once the
  socket is listening.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_daemon.py`:

```python
class SdNotifyTests(unittest.TestCase):
    def test_it_is_a_no_op_without_a_notify_socket(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(daemon.sd_notify("READY=1"))

    def test_it_sends_the_message_to_the_notify_socket(self):
        directory = tempfile.mkdtemp(prefix="catchfree-test-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "notify")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        listener.bind(path)
        self.addCleanup(listener.close)
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": path}):
            self.assertTrue(daemon.sd_notify("READY=1"))
        listener.settimeout(2)
        self.assertEqual(listener.recv(64), b"READY=1")
```

Add `import os`, `import shutil`, `import socket`, `import tempfile`, `from unittest import mock` to
that test module's imports if absent.

- [ ] **Step 2: Run to verify it fails**

Run: `python3 -m unittest tests.test_daemon -v`
Expected: FAIL — `AttributeError: module 'catchfree.daemon' has no attribute 'sd_notify'`

- [ ] **Step 3: Add `sd_notify` to `catchfree/daemon.py`**

```python
def sd_notify(message):
    """Tell systemd we are ready. Ten lines instead of a dependency.

    Type=notify means systemd holds dependent units until the socket is actually
    listening, rather than racing them against a fork.
    """
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):          # abstract namespace
        address = "\0" + address[1:]
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
        sock.connect(address)
        sock.sendall(message.encode("utf-8"))
        sock.close()
        return True
    except OSError:
        return False
```

and call it in `main`, immediately after `serve(...)` returns and before `serve_forever()`:

```python
    sd_notify("READY=1")
```

- [ ] **Step 4: Write `packaging/catchfreed.service`**

```ini
[Unit]
Description=catchfree Talk2M VPN service
Documentation=https://github.com/your-org/catchfree
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
ExecStart=/usr/bin/python3 -m catchfree.daemon --socket /run/catchfree/sock --group catchfree
# Group= makes the RuntimeDirectory group-owned so members can traverse it; the
# process still runs as uid 0 because creating a tap device and writing routes
# need CAP_NET_ADMIN.
Group=catchfree
RuntimeDirectory=catchfree
RuntimeDirectoryMode=0750
Restart=on-failure
RestartSec=5

# The tunnel is the point, so the network capabilities stay. Everything else goes.
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
RestrictNamespaces=yes
LockPersonality=yes

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 5: Verify the unit parses**

Run: `systemd-analyze verify packaging/catchfreed.service`
Expected: no output, or only warnings about the `ExecStart` path not existing on this box. Report
exactly what it printed. Do **not** install or start the unit — that is the operator's decision.

- [ ] **Step 6: Update the docs**

In `README.md`, add a section after Usage:

```markdown
## Running as a service

`connect` needs root, because it creates a tap device and writes the route table. Rather than
running the whole client as root, install the service and let it hold the tunnel:

```bash
sudo groupadd -f catchfree
sudo usermod -aG catchfree "$USER"        # log out and back in for this to take effect
sudo install -m644 packaging/catchfreed.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now catchfreed
```

After that `catchfree connect <device>` works as an ordinary user, and the tunnel outlives the
command that started it — closing the terminal does not drop it. `catchfree disconnect` or
`systemctl stop catchfreed` tears it down.

`--backend` picks explicitly: `auto` (prefer the service, fall back to running the tunnel in-process),
`service`, `direct`, or `fake` for canned data. `CATCHFREE_BACKEND` sets it for scripts.
```

In `CLAUDE.md`'s Layout table, add rows for `catchfree/rpc.py`, `catchfree/daemon.py` and
`catchfree/service.py`, and add to Ground rules:

```markdown
- **The daemon runs as root.** Everything it can reach must stay standard-library only, and
  `rpc.scrub` runs on everything leaving the process — it is the only process holding both the
  password and the OpenVPN private key, and its clients are unprivileged.
```

- [ ] **Step 7: Run the whole suite and commit**

```bash
python3 -m unittest discover -s tests -t . -v
git add catchfree/daemon.py packaging/catchfreed.service tests/test_daemon.py README.md CLAUDE.md
git commit -m "Add the systemd unit and readiness notification

Type=notify holds dependent units until the socket is actually listening.
sd_notify is ten lines of stdlib rather than a dependency, which is the rule
for anything the root process can reach.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Done when

- The whole suite passes on a box with no root, no service running and no Talk2M account.
- `python3 -m catchfree.daemon --socket /tmp/cf.sock --group ""` runs unprivileged and answers
  `hello` over that socket.
- `catchfree --backend fake list` still works, and every phase 1 test still passes.
- `catchfree --backend service <cmd>` against a stopped service prints a message naming the cause and
  the fix, not a traceback.
- Nothing in `catchfree/` outside a future `gui/` imports anything that is not standard library.
- `systemd-analyze verify packaging/catchfreed.service` is clean.

**The live check is the operator's, not an agent's:** install the unit, join the group, log out and
back in, then `catchfree connect <your own device>` with no `sudo`, confirm `ip route` shows the
route, close the terminal, and confirm from a new one that `catchfree status` still reports connected.
That last step is the whole reason this phase exists.

Phase 3 (the pywebview GUI against `ServiceBackend`, developed against `FakeBackend`) starts from
here. Phase 3 does not depend on this phase being finished — the GUI can be built against
`FakeBackend` today — but it cannot open a real tunnel until this lands, because the design forbids
running a webview as root.

# Phase 1: package refactor + Backend interface — Implementation Plan

> **Note:** the project was renamed to `catchfree` after this plan was executed. Names here have
> been updated to match; at execution time the package was `talk2m/` and the entry point was
> `talk2m_connect.py`.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn `catchfree.py` into the `catchfree` package with a testable core, a `Backend`
interface with `DirectBackend` and `FakeBackend`, and the project's first unit tests — with the CLI's
commands, flags, stdout formats and exit codes unchanged.

**Architecture:** Extract the single file into narrow modules split by responsibility, pulling pure
logic (ovpn config generation, endpoint choice, log-line parsing, route planning, fault translation)
out from behind I/O so it can be tested without a network or root. The connect sequence becomes a
`ConnectSession` state machine that emits events, which phase 2's daemon reuses unchanged and phase
3's GUI renders. `Backend` is the seam both front-ends program against.

**Tech Stack:** Python 3.9+, standard library only. Tests use `unittest` (stdlib) — deliberately not
pytest, so the suite runs on any box with no install, matching how the tool itself ships.

## Global Constraints

- **Python 3.9+.** No `X | Y` annotations at runtime, no `match`. Use `from __future__ import
  annotations` where annotations help, or `typing.Optional`/`typing.List`.
- **Standard library only.** Every module in this phase. No third-party imports, including in tests.
- **No live API calls in tests.** Fakes only. The live canary is run by a human at Task 9.
- **`tests/` is a package.** `tests/__init__.py` must exist and stay committed, or
  `python3 -m unittest discover -s tests -t .` cannot import the directory on a clean checkout.
- **Never print, log or return `userCertificate.pvk`, `cert`, `ca`, or a password.** `dump` redacts;
  events and logs must too. There is a test for this in Task 6.
- **`dev tap` and `comp-lzo` stay in the ovpn config.** Both are load-bearing traps documented in
  `CLAUDE.md`; Task 3 adds regression tests that pin them.
- **`catchfree.py` keeps working, untouched, until Task 9.** The package is built alongside it,
  so every commit up to that point leaves a working tool. Task 9 flips it to a shim in one step.
- **Commit style matches the repo:** imperative sentence case, no `feat:` prefixes, and every commit
  ends with `Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>`.
- **Never call `connectDevice`, `disconnectDevice` or `wakeup` against production while testing.**

## File structure

Created in this phase:

| path | responsibility |
|---|---|
| `catchfree/__init__.py` | version constant, nothing else |
| `catchfree/__main__.py` | `python3 -m catchfree` entry point |
| `catchfree/errors.py` | `Talk2MError`, `Fault`, fault-code → human message |
| `catchfree/protocol.py` | SSL context, transport, `Talk2M` XML-RPC client, `REMOTE_CLASSES` |
| `catchfree/vpn.py` | ovpn config, endpoint choice, openvpn process, route planning |
| `catchfree/session.py` | `ConnectSession` — the connect/teardown state machine, emits events |
| `catchfree/dump.py` | `collect()` — everything `cmd_dump` gathers |
| `catchfree/backend.py` | `Backend` ABC, `DirectBackend`, `FakeBackend` |
| `catchfree/cli.py` | argparse, commands, credential loading, `main()` |
| `tests/` | one module per unit under test |

Modified at Task 9 only: `catchfree.py` becomes a shim. `CLAUDE.md` and `README.md` at Task 10.

Not in this phase (they are phase 2+): `catchfree/daemon.py`, the socket protocol, the GUI.

---

### Task 1: Package skeleton and fault translation

**Files:**
- Create: `catchfree/__init__.py`
- Create: `catchfree/errors.py`
- Create: `tests/__init__.py` (empty — Python 3.11+ dropped namespace-package discovery, so
  `unittest discover -s tests -t .` fails to import `tests/` without it)
- Test: `tests/test_errors.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `Talk2MError(message, fault=None)` with a `.fault` attribute;
  `Fault(code: Optional[int], name: str, message: str, hint: str, raw: str)` as a `NamedTuple`;
  `describe_fault(code: Optional[int], fault_string: str) -> Fault`. Every later task raises
  `Talk2MError` and nothing else for protocol failures.

- [ ] **Step 1: Create the package marker**

`catchfree/__init__.py`:

```python
"""Talk2M client: protocol, tunnel and front-ends.

Protocol notes live in PROTOCOL.md (reverse-engineered from eCatcher 7.0.3
for interoperability).
"""

__version__ = "0.2.0"
```

- [ ] **Step 2: Write the failing tests**

`tests/test_errors.py`:

```python
import unittest

from catchfree.errors import Fault, Talk2MError, describe_fault


class DescribeFaultTests(unittest.TestCase):
    def test_java_class_name_wins_over_code(self):
        fault = describe_fault(
            1100, "biz.ewon.talk2m.exception.EwonOffline: device is not reachable"
        )
        self.assertEqual(fault.name, "EwonOffline")
        self.assertEqual(fault.message, "The Ewon is offline.")
        self.assertIn("powered on", fault.hint)

    def test_falls_back_to_the_numeric_code(self):
        # Talk2M answers 1050 with a bare "Incorrect Login", no class name.
        fault = describe_fault(1050, "Incorrect Login")
        self.assertEqual(fault.name, "InvalidCredentials")
        self.assertEqual(fault.message, "Incorrect account, user or password.")

    def test_bare_known_name_without_a_package(self):
        fault = describe_fault(None, "MaximumNumberOfConnectedUserReached")
        self.assertEqual(fault.name, "MaximumNumberOfConnectedUserReached")
        self.assertIn("one device per user", fault.hint)

    def test_prose_is_not_mistaken_for_a_class_name(self):
        # "Incorrect" is capitalised and would parse as a class name without a guard.
        fault = describe_fault(None, "Incorrect Login")
        self.assertEqual(fault.name, "Unknown")

    def test_unknown_fault_keeps_the_raw_text(self):
        fault = describe_fault(9999, "kaboom")
        self.assertEqual(fault.name, "Unknown")
        self.assertIn("kaboom", fault.message)
        self.assertEqual(fault.raw, "kaboom")

    def test_session_expiry_is_actionable(self):
        fault = describe_fault(1051, "biz.ewon.talk2m.exception.SessionExpired: expired")
        self.assertEqual(fault.message, "Session expired, log in again.")


class Talk2MErrorTests(unittest.TestCase):
    def test_carries_the_fault(self):
        fault = describe_fault(1051, "SessionExpired")
        error = Talk2MError(fault.message, fault=fault)
        self.assertEqual(str(error), "Session expired, log in again.")
        self.assertIs(error.fault, fault)

    def test_fault_is_optional(self):
        self.assertIsNone(Talk2MError("plain").fault)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cd /home/bdu/Develop/catchfree && python3 -m unittest discover -s tests -t . -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.errors'`

- [ ] **Step 4: Write the implementation**

`catchfree/errors.py`:

```python
"""Faults, and how to say them in English.

Apache XML-RPC puts the Java exception class name in faultString, so the class
name is the reliable discriminator. The numeric code is coarse -- 1100 covers
both a genuine internal error and the decommissioned as.pro stub. PROTOCOL.md
section 2 has the observed codes.
"""

import re
from typing import NamedTuple, Optional


class Fault(NamedTuple):
    code: Optional[int]
    name: str
    message: str
    hint: str
    raw: str


class Talk2MError(Exception):
    """Anything the API, the tunnel or the routing layer refuses to do."""

    def __init__(self, message, fault=None):
        super().__init__(message)
        self.fault = fault


# name -> (what happened, what to do about it)
FAULTS = {
    "InvalidClient": (
        "Talk2M rejected this client.",
        "Login must use Session.startAndGetInfoWithSecondStep; the legacy "
        "startAndGetInfo answers 1001 whatever you send it. See PROTOCOL.md.",
    ),
    "InvalidClientInterfaceVersion": (
        "Talk2M rejected this client's version.",
        "HMS has tightened the eCatcher revision header. Set CATCHFREE_REVISION to "
        "a current eCatcher version.",
    ),
    "InvalidCredentials": (
        "Incorrect account, user or password.",
        "All three have to match -- check the account name as well as the username.",
    ),
    "InvalidToken": ("Session expired, log in again.", ""),
    "SessionExpired": ("Session expired, log in again.", ""),
    "PasswordExpired": (
        "This Talk2M password has expired.",
        "Change it on the Talk2M portal, then log in again.",
    ),
    "MaximumNumberOfConnectedUserReached": (
        "Another session is already connected as this user.",
        "Talk2M allows one device per user. Disconnect the other session, or use "
        "a different Talk2M user.",
    ),
    "MaximumNumberOfConnectedDeviceReached": (
        "This device already has its maximum number of connected users.",
        "Someone else is on it. Wait, or ask them to disconnect.",
    ),
    "EwonOffline": (
        "The Ewon is offline.",
        "It has to be powered on and connected to Talk2M before you can reach it.",
    ),
    "DeviceNotOnline": (
        "The Ewon is offline.",
        "It has to be powered on and connected to Talk2M before you can reach it.",
    ),
    "ClientNotConnectedToVPN": (
        "Talk2M does not see our VPN tunnel.",
        "The tunnel came up locally but Talk2M has not registered it. Check that "
        "UDP 1194 outbound is not being dropped.",
    ),
    "MaxTraficReached": (  # HMS's spelling, kept so the name matches the wire
        "The account has used its traffic allowance.",
        "Check the account's consumption on the Talk2M portal.",
    ),
    "OutOfCredit": (
        "The account is out of credit.",
        "Top it up on the Talk2M portal.",
    ),
    "InternalError": ("Talk2M reported an internal error.", ""),
}

# Codes worth naming when faultString carries no class name.
CODE_NAMES = {
    1001: "InvalidClient",
    1004: "InvalidClientInterfaceVersion",
    1050: "InvalidCredentials",
    1051: "InvalidToken",
    1100: "InternalError",
}


def _class_name(fault_string):
    """The Java exception class name, if faultString actually carries one.

    Guarded: a bare capitalised word like "Incorrect Login" must not parse as a
    class, or every prose fault becomes a mystery type.
    """
    match = re.match(r"\s*([A-Za-z_][A-Za-z0-9_.]*)", fault_string or "")
    if not match:
        return None
    token = match.group(1)
    if "." in token:
        return token.rsplit(".", 1)[-1]
    return token if token in FAULTS else None


def describe_fault(code, fault_string):
    """Translate an XML-RPC fault into something worth showing a person."""
    raw = fault_string or ""
    name = _class_name(raw) or CODE_NAMES.get(code)
    if name in FAULTS:
        message, hint = FAULTS[name]
        return Fault(code, name, message, hint, raw)
    detail = raw.strip() or "no detail"
    suffix = " (code %s)" % code if code is not None else ""
    return Fault(code, "Unknown", "Talk2M refused: %s%s" % (detail, suffix), "", raw)
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m unittest discover -s tests -t . -v`
Expected: PASS, 8 tests.

- [ ] **Step 6: Commit**

```bash
git add catchfree/__init__.py catchfree/errors.py tests/test_errors.py
git commit -m "Add the catchfree package and fault translation

Maps the fault codes and Java exception names from PROTOCOL.md to sentences
worth showing a person, with a hint for the ones that have an action.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 2: The XML-RPC client

**Files:**
- Create: `catchfree/protocol.py`
- Test: `tests/test_protocol.py`
- Reference: `catchfree.py:31-59` (constants), `:69-213` (the code being moved)

**Interfaces:**
- Consumes: `catchfree.errors.Talk2MError`, `describe_fault`.
- Produces: `Talk2M(server=ACCOUNT_SERVER, proxy_factory=None)` with `.token`, `.user_id`,
  `.startup`, and methods `login(user, password, account, sms_code=None, send_sms=False) -> dict`,
  `logout()`, `api(remote_class)`, `certificate()`, `vpn_endpoints(device_id)`, `user_connection()`,
  `connect_device(device_id)`, `disconnect_device(device_id)`, `close_user_tunnel()`, `devices()`,
  `find_device(name_or_id)`. Module constants `ACCOUNT_SERVER`, `CLIENT_REVISION`,
  `ECATCHER_CLIENT_ID`, `REMOTE_CLASSES`, `PROTO_UDP`, `PROTO_TCP`, `PROTO_NAP`, `PROTO_NAMES`,
  `STATUS_ONLINE`.

**Behaviour change from the original, deliberate:** `login()` no longer raises when 2FA is required.
It returns the `StartupInfo` with `twoStepAuthenticationInfo` present and leaves `.token` as `None`,
so callers decide what to do. The CLI reproduces the old message in Task 9.

- [ ] **Step 1: Write the failing tests**

`tests/test_protocol.py`:

```python
import unittest
import xmlrpc.client

from catchfree.errors import Talk2MError
from catchfree.protocol import ECATCHER_CLIENT_ID, Talk2M


class FakeMethod:
    def __init__(self, proxy, name):
        self.proxy = proxy
        self.name = name

    def __call__(self, *args):
        self.proxy.calls.append((self.name, args))
        result = self.proxy.responses.get(self.name)
        if isinstance(result, Exception):
            raise result
        return result


class FakeNamespace:
    def __init__(self, proxy, remote_class):
        self.proxy = proxy
        self.remote_class = remote_class

    def __getattr__(self, method):
        return FakeMethod(self.proxy, "%s.%s" % (self.remote_class, method))


class FakeProxy:
    """Stands in for xmlrpc.client.ServerProxy and records what was called."""

    def __init__(self, url, calls, responses):
        self.url = url
        self.calls = calls
        self.responses = responses

    def __getattr__(self, remote_class):
        return FakeNamespace(self, remote_class)


def make_api(responses=None):
    calls = []
    urls = []
    responses = responses or {}

    def factory(url):
        urls.append(url)
        return FakeProxy(url, calls, responses)

    api = Talk2M(server="example.test", proxy_factory=factory)
    return api, calls, urls


STARTUP = {
    "token": "tok-1",
    "loggedUserInfo": {"id": 77},
    "accountPublicInfo": {"name": "Acme"},
    "deviceInfos": [
        {"id": 1, "name": "MACHINE-042", "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"},
        {"id": 2, "name": "PUMP-7", "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0"},
    ],
}


class ModuleRoutingTests(unittest.TestCase):
    def test_connection_is_served_by_the_connections_module(self):
        # The URL segment and the remote class differ -- CLAUDE.md trap 4.
        api, calls, urls = make_api({"Connection.getCertificate": {"ca": "x"}})
        api.token = "tok"
        api.certificate()
        self.assertEqual(urls, ["https://example.test/clientServices/Connections/index.php"])
        self.assertEqual(calls[0][0], "Connection.getCertificate")

    def test_servers_is_served_by_the_session_module(self):
        api, _calls, urls = make_api({"Servers.getMyLocation": {}})
        api.api("Servers").getMyLocation()
        self.assertEqual(urls, ["https://example.test/clientServices/Session/index.php"])

    def test_unknown_remote_class_is_refused(self):
        api, _calls, _urls = make_api()
        with self.assertRaises(Talk2MError):
            api.api("NoSuchThing")

    def test_proxies_are_reused_per_url_module(self):
        api, _calls, urls = make_api({"Device.getServiceInfos": [], "DevicePool.getList": []})
        api.api("Device").getServiceInfos("t", [])
        api.api("DevicePool").getList("t")
        self.assertEqual(len(urls), 1)


class LoginTests(unittest.TestCase):
    def test_uses_the_two_step_call_with_the_hardcoded_application_id(self):
        api, calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": STARTUP})
        api.login("bob", "hunter2", "Acme")
        name, args = calls[0]
        # CLAUDE.md traps 2 and 3: the two-step call, and the application id.
        self.assertEqual(name, "Session.startAndGetInfoWithSecondStep")
        self.assertEqual(args[0]["username"], "bob")
        self.assertEqual(args[0]["accountName"], "Acme")
        self.assertEqual(args[0]["smsCode"], "")
        self.assertEqual(args[1], {"uniqueID": ECATCHER_CLIENT_ID})
        self.assertFalse(args[2]["rememberThisComputer"])
        self.assertEqual(api.token, "tok-1")
        self.assertEqual(api.user_id, 77)

    def test_two_step_challenge_returns_instead_of_raising(self):
        challenge = {"twoStepAuthenticationInfo": {"remainingAttemptCount": 2,
                                                   "primaryPhoneNumberTail": "42"}}
        api, _calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": challenge})
        info = api.login("bob", "hunter2", "Acme")
        self.assertIn("twoStepAuthenticationInfo", info)
        self.assertIsNone(api.token)
        self.assertIsNone(api.startup)

    def test_sms_code_is_passed_through(self):
        api, calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": STARTUP})
        api.login("bob", "hunter2", "Acme", sms_code="123456", send_sms=True)
        self.assertEqual(calls[0][1][0]["smsCode"], "123456")
        self.assertTrue(calls[0][1][2]["sendSmsToPrimaryPhone"])

    def test_faults_become_translated_catchfree_errors(self):
        fault = xmlrpc.client.Fault(1050, "Incorrect Login")
        api, _calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": fault})
        with self.assertRaises(Talk2MError) as caught:
            api.login("bob", "wrong", "Acme")
        self.assertEqual(caught.exception.fault.name, "InvalidCredentials")
        self.assertIn("Incorrect account", str(caught.exception))


class FindDeviceTests(unittest.TestCase):
    def setUp(self):
        self.api, _calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": STARTUP})
        self.api.login("bob", "hunter2", "Acme")

    def test_by_name(self):
        self.assertEqual(self.api.find_device("MACHINE-042")["id"], 1)

    def test_by_id_as_string_or_int(self):
        self.assertEqual(self.api.find_device("2")["name"], "PUMP-7")
        self.assertEqual(self.api.find_device(2)["name"], "PUMP-7")

    def test_unknown_device_names_the_account(self):
        with self.assertRaises(Talk2MError) as caught:
            self.api.find_device("NOPE")
        self.assertIn("Acme", str(caught.exception))


class LogoutTests(unittest.TestCase):
    def test_clears_the_token_even_if_stop_faults(self):
        fault = xmlrpc.client.Fault(1051, "SessionExpired")
        api, _calls, _urls = make_api({"Session.stop": fault})
        api.token = "tok-1"
        api.logout()
        self.assertIsNone(api.token)

    def test_is_a_no_op_without_a_token(self):
        api, calls, _urls = make_api()
        api.logout()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_protocol -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.protocol'`

- [ ] **Step 3: Create `catchfree/protocol.py` by moving code**

Move verbatim from `catchfree.py` (do not retype — copy, so the comments that record the traps
survive intact):

- `:36-59` — `ACCOUNT_SERVER`, `CLIENT_REVISION`, `ECATCHER_CLIENT_ID`, `REMOTE_CLASSES`,
  `PROTO_UDP`, `PROTO_TCP`, `PROTO_NAP`, `PROTO_NAMES`, `STATUS_ONLINE`. Do **not** move
  `IS_WINDOWS` (`:31`) — nothing in `protocol.py` uses it, and Task 3 defines it in `catchfree/vpn.py`,
  which is where the platform-dependent code lives.
- `:69-79` — `make_ssl_context`
- `:82-92` — `_Transport`
- `:95-213` — the `Talk2M` class

Then apply exactly these five changes:

```python
# 1. at the top of the file
from .errors import Talk2MError, describe_fault

# 2. __init__ gains an injectable proxy factory, so tests need no network
    def __init__(self, server=ACCOUNT_SERVER, proxy_factory=None):
        self.server = server
        self.token = None
        self.user_id = None
        self.startup = None
        self._modules = {}
        self._proxy_factory = proxy_factory or _default_proxy

# 3. _module builds through the factory
    def _module(self, url_module, remote_class):
        """Return a bound method namespace.

        The URL segment and the XML-RPC remote class are not the same thing:
        Connections/index.php exposes methods named "Connection.connectDevice".
        Attribute access on ServerProxy builds that dotted method name for us.
        """
        if url_module not in self._modules:
            url = "https://%s/clientServices/%s/index.php" % (self.server, url_module)
            self._modules[url_module] = self._proxy_factory(url)
        return getattr(self._modules[url_module], remote_class)

# 4. _call translates the fault instead of stringifying it
    @staticmethod
    def _call(fn, *args):
        try:
            return fn(*args)
        except xmlrpc.client.Fault as fault:
            info = describe_fault(fault.faultCode, fault.faultString)
            raise Talk2MError(info.message, fault=info) from None

# 5. logout must not propagate a faulted Session.stop.
#    The original's try/finally cleared the token and re-raised, and main()
#    calls logout() from a finally: -- so an expired token turned a command
#    that had already succeeded into an uncaught traceback. But swallowing
#    *every* fault would hide a client-version rejection, which is exactly the
#    breakage CLAUDE.md says to expect and watch for. So: silent for a dead
#    token, one warning line for anything else, never raises.
EXPECTED_LOGOUT_FAULTS = ("InvalidToken", "SessionExpired")

    def logout(self):
        if self.token:
            try:
                self._call(self._session().stop, self.token)
            except Talk2MError as exc:
                if not (exc.fault and exc.fault.name in EXPECTED_LOGOUT_FAULTS):
                    print("warning: logout failed: %s" % exc, file=sys.stderr)
            finally:
                self.token = None
```

(`EXPECTED_LOGOUT_FAULTS` goes with the module constants, not inside the class; `sys` joins the
imports.)

with the default factory defined above the class:

```python
def _default_proxy(url):
    return xmlrpc.client.ServerProxy(
        url, transport=_Transport(), allow_none=True, use_builtin_types=True
    )
```

- [ ] **Step 4: Make `login` return the two-step challenge instead of raising**

Replace the body of `login` (originally `catchfree.py:140-160`) and delete
`_describe_two_step` (`:162-175`) — the CLI grows its own copy of that message in Task 9:

```python
    def login(self, user, password, account, sms_code=None, send_sms=False):
        """eCatcher 7 always logs in through the two-step call, 2FA enabled or not.

        The plain Session.startAndGetInfo is legacy and not what the client uses.

        Returns the StartupInfo. When the account demands a second factor the
        response carries twoStepAuthenticationInfo, no token is set, and it is
        the caller's job to collect a code and call again -- the protocol layer
        does not decide how to ask.
        """
        info = self._call(
            self._session().startAndGetInfoWithSecondStep,
            {"username": user, "password": password, "accountName": account,
             "smsCode": sms_code or ""},
            {"uniqueID": ECATCHER_CLIENT_ID},
            {"sendSmsToPrimaryPhone": bool(send_sms),
             "rememberThisComputer": False,
             "isTwoStepAutorized": True},
        )
        if info.get("twoStepAuthenticationInfo"):
            return info
        self.startup = info
        self.token = info["token"]
        self.user_id = info["loggedUserInfo"]["id"]
        return info
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_protocol -v`
Expected: PASS, 13 tests.

- [ ] **Step 6: Commit**

```bash
git add catchfree/protocol.py tests/test_protocol.py
git commit -m "Extract the XML-RPC client into catchfree.protocol

Same calls and same headers, with an injectable proxy factory so the module
can be tested without touching production Talk2M. login() now returns the
two-step challenge rather than raising, leaving the question of how to ask
for a code to the caller.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 3: OpenVPN config and endpoint choice

**Files:**
- Create: `catchfree/vpn.py`
- Test: `tests/test_vpn_config.py`
- Reference: `catchfree.py:219-313`

**Interfaces:**
- Consumes: `catchfree.errors.Talk2MError`, `catchfree.protocol.PROTO_UDP/PROTO_TCP/PROTO_NAP/PROTO_NAMES`.
- Produces: `IS_WINDOWS`, `ECATCHER_OPENVPN`, `ECATCHER_TAP`, `is_admin()`, `find_openvpn()`,
  `openvpn_supports_allow_compression(binary)`, `pick_endpoint(endpoint_info, prefer=None)`,
  `build_ovpn_config(endpoint, allow_compression=False, windows_tap=None) -> str`,
  `write_session_files(workdir, cert, endpoint, binary) -> str`.

- [ ] **Step 1: Write the failing tests**

`tests/test_vpn_config.py`:

```python
import unittest

from catchfree.errors import Talk2MError
from catchfree.vpn import build_ovpn_config, pick_endpoint

UDP = {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 1194, "protocol": 0}
TCP = {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 443, "protocol": 1}
NAP = {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 443, "protocol": 2}


class BuildConfigTests(unittest.TestCase):
    def test_layer_two_is_not_negotiable(self):
        # CLAUDE.md trap 5: the server pushes an L2 config, there is no tun fallback.
        self.assertIn("dev tap", build_ovpn_config(UDP))
        self.assertNotIn("dev tun", build_ovpn_config(UDP))

    def test_comp_lzo_is_always_present(self):
        # CLAUDE.md trap 6: dropping it is a silent framing mismatch, not an error.
        self.assertIn("comp-lzo", build_ovpn_config(UDP))

    def test_udp_endpoint(self):
        config = build_ovpn_config(UDP)
        self.assertIn("proto udp", config)
        self.assertIn("remote client.vpn12.talk2m.com 1194", config)

    def test_tcp_endpoint_uses_the_client_variant(self):
        self.assertIn("proto tcp-client", build_ovpn_config(TCP))

    def test_falls_back_to_the_ip_when_there_is_no_hostname(self):
        endpoint = dict(UDP, hostname=None)
        self.assertIn("remote 1.2.3.4 1194", build_ovpn_config(endpoint))

    def test_allow_compression_only_on_openvpn_25_and_up(self):
        self.assertIn("allow-compression yes", build_ovpn_config(UDP, allow_compression=True))
        self.assertNotIn("allow-compression", build_ovpn_config(UDP, allow_compression=False))

    def test_windows_tap_lines_are_opt_in(self):
        plain = build_ovpn_config(UDP)
        self.assertNotIn("dev-node", plain)
        self.assertNotIn("ip-win32", plain)
        windows = build_ovpn_config(UDP, windows_tap="Talk2m-eCatcher")
        self.assertIn('dev-node "Talk2m-eCatcher"', windows)
        self.assertIn("ip-win32 netsh", windows)

    def test_certificate_paths_stay_relative(self):
        # openvpn runs with cwd=workdir, which dodges backslash escaping on Windows.
        config = build_ovpn_config(UDP)
        self.assertIn("ca ca.crt", config)
        self.assertIn("cert client.crt", config)
        self.assertIn("key client.key", config)

    def test_server_certificate_is_verified(self):
        self.assertIn("remote-cert-tls server", build_ovpn_config(UDP))

    def test_no_blank_line_soup_when_options_are_off(self):
        config = build_ovpn_config(UDP)
        self.assertNotIn("\n\n", config)


class PickEndpointTests(unittest.TestCase):
    def test_prefers_udp_even_when_tcp_is_listed_first(self):
        chosen = pick_endpoint({"name": "vpn12", "EndPoints": [TCP, UDP]})
        self.assertEqual(chosen["protocol"], 0)

    def test_falls_back_to_tcp(self):
        chosen = pick_endpoint({"name": "vpn12", "EndPoints": [NAP, TCP]})
        self.assertEqual(chosen["protocol"], 1)

    def test_nap_only_is_refused_and_says_why(self):
        with self.assertRaises(Talk2MError) as caught:
            pick_endpoint({"name": "vpn12", "EndPoints": [NAP]})
        message = str(caught.exception)
        self.assertIn("vpn12", message)
        self.assertIn("stunnel", message)

    def test_no_endpoints_at_all(self):
        with self.assertRaises(Talk2MError):
            pick_endpoint({"name": "vpn12", "EndPoints": []})

    def test_explicit_preference_is_honoured(self):
        chosen = pick_endpoint({"name": "vpn12", "EndPoints": [TCP, UDP]}, prefer=(1, 0))
        self.assertEqual(chosen["protocol"], 1)


class WriteSessionFilesTests(unittest.TestCase):
    CERT = {
        "ca": "CA-PEM",
        "cert": "CERT-PEM",
        "pvk": "-----BEGIN PRIVATE KEY-----\nKEY\n-----END PRIVATE KEY-----",
    }

    def setUp(self):
        self.workdir = tempfile.mkdtemp(prefix="catchfree-test-")
        self.addCleanup(shutil.rmtree, self.workdir, True)

    def _write(self, cert=None):
        # The real helper shells out to `openvpn --version`; the version probe is
        # not what these tests are about.
        with mock.patch("catchfree.vpn.openvpn_supports_allow_compression", return_value=False):
            return write_session_files(self.workdir, cert or self.CERT, UDP, "/usr/sbin/openvpn")

    def test_writes_the_three_pem_files(self):
        self._write()
        for name, expected in (("ca.crt", "CA-PEM"), ("client.crt", "CERT-PEM")):
            with open(os.path.join(self.workdir, name)) as fh:
                self.assertEqual(fh.read(), expected + "\n")

    @unittest.skipIf(IS_WINDOWS, "POSIX file modes")
    def test_key_material_is_not_readable_by_other_users(self):
        self._write()
        for name in ("ca.crt", "client.crt", "client.key"):
            mode = os.stat(os.path.join(self.workdir, name)).st_mode & 0o777
            self.assertEqual(mode, 0o600, "%s is mode %o" % (name, mode))

    def test_a_pem_that_already_ends_in_a_newline_is_not_double_terminated(self):
        self._write(dict(self.CERT, ca="CA-PEM\n"))
        with open(os.path.join(self.workdir, "ca.crt")) as fh:
            self.assertEqual(fh.read(), "CA-PEM\n")

    def test_returns_a_config_path_and_never_inlines_the_key(self):
        path = self._write()
        self.assertEqual(path, os.path.join(self.workdir, "catchfree.ovpn"))
        with open(path) as fh:
            config = fh.read()
        # The config must reference the key by relative filename, never embed it.
        self.assertIn("key client.key", config)
        self.assertNotIn("PRIVATE KEY", config)
        self.assertIn("dev tap", config)


if __name__ == "__main__":
    unittest.main()
```

The imports this file needs: `os`, `shutil`, `tempfile`, `unittest`, `from unittest import mock`, and
from `catchfree.vpn`: `IS_WINDOWS`, `build_ovpn_config`, `pick_endpoint`, `write_session_files`.

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_vpn_config -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.vpn'`

- [ ] **Step 3: Write `catchfree/vpn.py`**

Move `catchfree.py:219-313` and restructure so config generation is a pure function:

```python
"""The tunnel: config generation, the openvpn process, and routes.

Everything above the process boundary is a pure function so it can be tested
without root, a tap device or a network.
"""

import os
import re
import shutil
import subprocess

from .errors import Talk2MError
from .protocol import PROTO_NAMES, PROTO_TCP, PROTO_UDP

IS_WINDOWS = os.name == "nt"

# eCatcher's own TAP adapter and bundled binary, reused when OpenVPN isn't installed separately.
ECATCHER_OPENVPN = r"C:\Program Files (x86)\eCatcher-Talk2M\Talk2mVpnService\bin\openvpn.exe"
ECATCHER_TAP = "Talk2m-eCatcher"

# Paths are relative: openvpn runs with cwd=workdir, which avoids backslash
# escaping headaches in the config file on Windows.
OVPN_TEMPLATE = """\
client
dev tap
proto %(proto)s
float
remote %(host)s %(port)s
ca ca.crt
cert client.crt
key client.key
tls-version-min 1.2
data-ciphers AES-256-GCM:AES-128-GCM
resolv-retry infinite
nobind
%(options)s
persist-key
persist-tun
remote-cert-tls server
tls-exit
verb 3
mute 20
"""


def build_ovpn_config(endpoint, allow_compression=False, windows_tap=None):
    """The client config for one endpoint.

    comp-lzo stays whatever the server says: it pushes "comp-lzo no", which
    means framing present and compression off. Dropping the directive is a
    silent framing mismatch, not a clean error.
    """
    options = ["comp-lzo"]
    if allow_compression:  # OpenVPN >= 2.5 refuses comp-lzo without it
        options.append("allow-compression yes")
    if windows_tap:
        # Windows has no tun/tap by default: use eCatcher's adapter, and let
        # openvpn set the address with netsh (what Talk2mVpnService passes too).
        options.append('dev-node "%s"' % windows_tap)
        options.append("ip-win32 netsh")
    return OVPN_TEMPLATE % {
        "proto": "udp" if endpoint["protocol"] == PROTO_UDP else "tcp-client",
        "host": endpoint["hostname"] or endpoint["ip"],
        "port": endpoint["port"],
        "options": "\n".join(options),
    }


def pick_endpoint(endpoint_info, prefer=None):
    """eCatcher probes reachability first; we just prefer UDP, then TCP."""
    endpoints = endpoint_info.get("EndPoints") or []
    for want in (prefer or (PROTO_UDP, PROTO_TCP)):
        for endpoint in endpoints:
            if endpoint.get("protocol") == want:
                return endpoint
    raise Talk2MError(
        "no UDP/TCP endpoint on %s (only %s); the 443/NAP fallback needs stunnel, "
        "not implemented"
        % (endpoint_info.get("name"),
           [PROTO_NAMES.get(e.get("protocol")) for e in endpoints])
    )


def is_admin():
    if IS_WINDOWS:
        import ctypes
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.geteuid() == 0


def find_openvpn():
    found = shutil.which("openvpn")
    if found:
        return found
    candidates = ([ECATCHER_OPENVPN, r"C:\Program Files\OpenVPN\bin\openvpn.exe"]
                  if IS_WINDOWS else ["/usr/sbin/openvpn", "/usr/bin/openvpn"])
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    raise Talk2MError(
        "openvpn not found. Install it (apt install openvpn / choco install openvpn)"
        if not IS_WINDOWS else
        "openvpn.exe not found, and eCatcher's bundled copy is missing from %s"
        % ECATCHER_OPENVPN
    )


def openvpn_supports_allow_compression(binary):
    out = subprocess.run([binary, "--version"], capture_output=True, text=True).stdout
    match = re.search(r"OpenVPN (\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2))) >= (2, 5) if match else False


def write_session_files(workdir, cert, endpoint, binary):
    """Write ca/cert/key at 0600 and the config, all inside workdir."""
    for filename, pem in (("ca.crt", cert["ca"]),
                          ("client.crt", cert["cert"]),
                          ("client.key", cert["pvk"])):
        path = os.path.join(workdir, filename)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            fh.write(pem if pem.endswith("\n") else pem + "\n")
    config = build_ovpn_config(
        endpoint,
        allow_compression=openvpn_supports_allow_compression(binary),
        windows_tap=ECATCHER_TAP if IS_WINDOWS else None,
    )
    config_path = os.path.join(workdir, "catchfree.ovpn")
    with open(config_path, "w") as fh:
        fh.write(config)
    return config_path
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_vpn_config -v`
Expected: PASS, 19 tests.

- [ ] **Step 5: Commit**

```bash
git add catchfree/vpn.py tests/test_vpn_config.py
git commit -m "Extract ovpn config generation and endpoint choice

build_ovpn_config is now a pure function, so the two directives that cost
hours to find -- dev tap and comp-lzo -- are pinned by tests instead of by
a comment.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 4: OpenVPN process and route planning

**Files:**
- Modify: `catchfree/vpn.py` (append)
- Test: `tests/test_vpn_runtime.py`
- Reference: `catchfree.py:316-355`

**Interfaces:**
- Consumes: everything from Task 3.
- Produces: `parse_openvpn_line(line) -> Optional[Tuple[str, str]]` where the first element is one of
  `"ifname"`, `"vpn_ip"`, `"ready"`; `Tunnel` (has `.proc`, `.ifname`, `.vpn_ip`, `.stop()`,
  `.poll()`, `.read_line()`); `start_openvpn(binary, workdir, on_line=None, timeout=60) -> Tunnel`;
  `parse_ip_route(output) -> List[IPv4Network]`; `local_networks() -> List[IPv4Network]`;
  `RoutePlan(mode: str, nets: List[IPv4Network], conflict: Optional[IPv4Network])`;
  `plan_routes(lan_net, ewon_lan_ip, local_nets, lan_device_ips=()) -> RoutePlan`;
  `route(action, net, via, dev)`.

- [ ] **Step 1: Write the failing tests**

`tests/test_vpn_runtime.py`:

```python
import ipaddress
import unittest

from catchfree.vpn import parse_ip_route, parse_openvpn_line, plan_routes


def net(text):
    return ipaddress.IPv4Network(text)


class ParseOpenVpnLineTests(unittest.TestCase):
    def test_linux_tap_device(self):
        line = "Wed Sep  3 10:00:01 2026 TUN/TAP device tap0 opened"
        self.assertEqual(parse_openvpn_line(line), ("ifname", "tap0"))

    def test_windows_named_adapter(self):
        line = "Wed Sep  3 10:00:01 2026 tap-windows6 device [Talk2m-eCatcher] opened"
        self.assertEqual(parse_openvpn_line(line), ("ifname", "Talk2m-eCatcher"))

    def test_vpn_address_from_the_push_reply(self):
        line = ("PUSH: Received control message: 'PUSH_REPLY,route-gateway 10.219.0.1,"
                "topology subnet,ping 10,comp-lzo no,ifconfig 10.219.12.44 255.255.0.0'")
        self.assertEqual(parse_openvpn_line(line), ("vpn_ip", "10.219.12.44"))

    def test_ready(self):
        line = "Wed Sep  3 10:00:09 2026 Initialization Sequence Completed"
        self.assertEqual(parse_openvpn_line(line), ("ready", ""))

    def test_uninteresting_lines_are_ignored(self):
        self.assertIsNone(parse_openvpn_line("Wed Sep  3 10:00:02 2026 UDP link local: (not bound)"))
        self.assertIsNone(parse_openvpn_line(""))


class ParseIpRouteTests(unittest.TestCase):
    OUTPUT = (
        "default via 192.168.1.1 dev wlan0 proto dhcp metric 600\n"
        "10.219.0.0/16 dev tap0 proto kernel scope link src 10.219.12.44\n"
        "169.254.0.0/16 dev wlan0 scope link metric 1000\n"
        "192.168.1.0/24 dev wlan0 proto kernel scope link src 192.168.1.23\n"
        "172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1 linkdown\n"
    )

    def test_extracts_the_networks(self):
        nets = parse_ip_route(self.OUTPUT)
        self.assertIn(net("192.168.1.0/24"), nets)
        self.assertIn(net("172.17.0.0/16"), nets)

    def test_default_route_is_dropped(self):
        # 0.0.0.0/0 overlaps everything; keeping it makes every LAN a conflict.
        self.assertNotIn(net("0.0.0.0/0"), parse_ip_route(self.OUTPUT))

    def test_link_local_is_dropped(self):
        self.assertNotIn(net("169.254.0.0/16"), parse_ip_route(self.OUTPUT))

    def test_survives_junk(self):
        self.assertEqual(parse_ip_route("nonsense\n\n"), [])


class PlanRoutesTests(unittest.TestCase):
    def test_no_overlap_routes_the_whole_subnet(self):
        plan = plan_routes(net("192.168.77.0/24"), "192.168.77.1", [net("192.168.1.0/24")])
        self.assertEqual(plan.mode, "subnet")
        self.assertEqual(plan.nets, [net("192.168.77.0/24")])
        self.assertIsNone(plan.conflict)

    def test_exact_overlap_falls_back_to_host_routes(self):
        plan = plan_routes(
            net("192.168.77.0/24"), "192.168.77.1", [net("192.168.77.0/24")],
            lan_device_ips=["192.168.77.10", "192.168.77.22"],
        )
        self.assertEqual(plan.mode, "hosts")
        self.assertEqual(plan.conflict, net("192.168.77.0/24"))
        self.assertEqual(
            plan.nets,
            [net("192.168.77.1/32"), net("192.168.77.10/32"), net("192.168.77.22/32")],
        )

    def test_a_local_supernet_also_conflicts(self):
        plan = plan_routes(net("192.168.77.0/24"), "192.168.77.1", [net("192.168.0.0/16")])
        self.assertEqual(plan.mode, "hosts")

    def test_host_routes_are_deduplicated_and_ordered(self):
        plan = plan_routes(
            net("192.168.77.0/24"), "192.168.77.1", [net("192.168.77.0/24")],
            lan_device_ips=["192.168.77.10", "192.168.77.1", "192.168.77.10"],
        )
        self.assertEqual(plan.nets, [net("192.168.77.1/32"), net("192.168.77.10/32")])

    def test_conflict_with_nothing_reachable_still_routes_the_ewon(self):
        plan = plan_routes(net("192.168.77.0/24"), "192.168.77.1", [net("192.168.77.0/24")])
        self.assertEqual(plan.nets, [net("192.168.77.1/32")])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_vpn_runtime -v`
Expected: FAIL — `ImportError: cannot import name 'parse_openvpn_line'`

- [ ] **Step 3: Append the implementation to `catchfree/vpn.py`**

Add `import ipaddress` and `from typing import List, NamedTuple, Optional` at the top, then:

```python
# Linux: "TUN/TAP device tap0 opened" -- Windows: "tap-windows6 device [Talk2m-eCatcher] opened"
_IFNAME_BRACKET = re.compile(r"device \[([^\]]+)\] opened")
_IFNAME_PLAIN = re.compile(r"TUN/TAP device (\S+) opened")
# The address arrives inside the server's PUSH_REPLY: "...,ifconfig 10.219.12.44 255.255.0.0"
_VPN_IP = re.compile(r"ifconfig (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)")


def parse_openvpn_line(line):
    """One openvpn log line -> (what it told us, the value), or None.

    Kinds: "ifname", "vpn_ip", "ready".
    """
    if not line:
        return None
    match = _IFNAME_BRACKET.search(line) or _IFNAME_PLAIN.search(line)
    if match:
        return ("ifname", match.group(1))
    match = _VPN_IP.search(line)
    if match:
        return ("vpn_ip", match.group(1))
    if "Initialization Sequence Completed" in line:
        return ("ready", "")
    return None


class Tunnel:
    """A running openvpn process and what it told us about itself."""

    def __init__(self, proc):
        self.proc = proc
        self.ifname = None
        self.vpn_ip = None

    def read_line(self):
        return self.proc.stdout.readline()

    def poll(self):
        return self.proc.poll()

    def stop(self, timeout=10):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def start_openvpn(binary, workdir, on_line=None, timeout=60):
    """Start openvpn and wait for Initialization Sequence Completed.

    on_line receives every log line as it arrives, so callers can stream it
    without this function deciding where output belongs.
    """
    proc = subprocess.Popen(
        [binary, "--config", "catchfree.ovpn"], cwd=workdir,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    tunnel = Tunnel(proc)
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = tunnel.read_line()
        if not line:
            raise Talk2MError("openvpn exited during startup (rc=%s)" % proc.poll())
        line = line.rstrip()
        if on_line:
            on_line(line)
        parsed = parse_openvpn_line(line)
        if not parsed:
            continue
        kind, value = parsed
        if kind == "ifname":
            tunnel.ifname = value
        elif kind == "vpn_ip":
            tunnel.vpn_ip = value
        elif kind == "ready":
            return tunnel
    tunnel.stop()
    raise Talk2MError("openvpn did not come up within %ss" % timeout)


_IGNORED_LOCAL = (ipaddress.IPv4Network("0.0.0.0/0"),
                  ipaddress.IPv4Network("169.254.0.0/16"))


def parse_ip_route(output):
    """Networks from `ip route show`, minus the ones that overlap everything."""
    nets = []
    for line in output.splitlines():
        token = line.split()[0] if line.split() else ""
        if token == "default":
            continue
        try:
            candidate = ipaddress.IPv4Network(token, strict=False)
        except ValueError:
            continue
        if candidate in _IGNORED_LOCAL or candidate in nets:
            continue
        nets.append(candidate)
    return nets


def local_networks():
    """What this host is already on. Empty on Windows -- see phase 5."""
    if IS_WINDOWS:
        return []
    result = subprocess.run(["ip", "route", "show"], capture_output=True, text=True)
    return parse_ip_route(result.stdout) if result.returncode == 0 else []


class RoutePlan(NamedTuple):
    mode: str                     # "subnet" or "hosts"
    nets: List[ipaddress.IPv4Network]
    conflict: Optional[ipaddress.IPv4Network]


def plan_routes(lan_net, ewon_lan_ip, local_nets, lan_device_ips=()):
    """Decide what to add to the route table.

    If the Ewon's LAN overlaps a network this host is already on, routing the
    whole subnet would steal traffic from the user's own network. eCatcher
    falls back to host routes for the Ewon plus each known LAN device, and so
    do we (PROTOCOL.md section 3, step 7).
    """
    for local in local_nets:
        if lan_net.overlaps(local):
            hosts = []
            for address in [ewon_lan_ip] + list(lan_device_ips):
                if not address:
                    continue
                host = ipaddress.IPv4Network("%s/32" % address)
                if host not in hosts:
                    hosts.append(host)
            return RoutePlan("hosts", hosts, local)
    return RoutePlan("subnet", [lan_net], None)


def route(action, net, via, dev):
    """action is "add" or "del". net is an IPv4Network, via the Ewon's VPN ip."""
    if IS_WINDOWS:
        # route.exe resolves the interface from the gateway, which is on the TAP subnet.
        cmd = ["route", "add" if action == "add" else "delete",
               str(net.network_address), "mask", str(net.netmask), via]
        if action == "add":
            cmd += ["metric", "30"]
    else:
        cmd = ["ip", "route", action, str(net), "via", via, "dev", dev]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if action == "add" and result.returncode != 0:
        raise Talk2MError("route add failed: %s" % (result.stderr or result.stdout).strip())
```

Add `import time` to the module imports.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_vpn_runtime -v`
Expected: PASS, 14 tests.

- [ ] **Step 5: Run the whole suite**

Run: `python3 -m unittest discover -s tests -t . -v`
Expected: every test passes, output pristine. Do not treat a
higher count than the plan predicted as a failure -- review fixes add tests.

- [ ] **Step 6: Commit**

```bash
git add catchfree/vpn.py tests/test_vpn_runtime.py
git commit -m "Add openvpn log parsing and route conflict planning

plan_routes implements the host-route fallback eCatcher uses when the Ewon's
LAN overlaps a network the host is already on -- previously we would have
added the subnet route regardless and broken the user's own network.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 5: The connect state machine

**Files:**
- Create: `catchfree/session.py`
- Test: `tests/test_session.py`
- Reference: `catchfree.py:505-581` (`cmd_connect`, the sequence being turned into a class)

**Interfaces:**
- Consumes: `catchfree.protocol.Talk2M`, `catchfree.vpn` (all of Task 3 and 4), `catchfree.errors`.
- Produces: `State` (str constants `IDLE`, `CONNECTING`, `CONNECTED`, `DISCONNECTING` — the
  `AUTHENTICATING`/`AUTHENTICATED` states in the design doc's §2 machine belong to the daemon,
  which owns login; `ConnectSession` never authenticates, so those constants would be dead here);
  `Event(step, status, message, detail)` NamedTuple where `status` is
  `"start"|"ok"|"fail"` and `step` is one of `"endpoint"`, `"tunnel"`, `"registered"`, `"device"`,
  `"route"`; `STEPS` — the five in order; `ConnectSession(api, on_event=None, tunnel_starter=None,
  route_applier=None, local_nets=None, workdir_factory=None, poll_interval=0.25, poll_timeout=60)`
  with `.state`, `.connect(device_id) -> dict`, `.disconnect()`, `.status() -> dict`.

The injectable `tunnel_starter(binary, workdir, on_line) -> Tunnel` and `route_applier(action, net,
via, dev)` are what make this testable without root; production passes `vpn.start_openvpn` and
`vpn.route`.

- [ ] **Step 1: Write the failing tests**

`tests/test_session.py`:

```python
import ipaddress
import threading
import time
import unittest

from catchfree.errors import Talk2MError
from catchfree.session import ConnectSession, State

DEVICE = {"id": 1, "name": "MACHINE-042", "sn": "1904-0031",
          "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"}
ENDPOINTS = {"name": "vpn12", "EndPoints": [
    {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 1194, "protocol": 0}]}


class FakeTunnel:
    """A tunnel that keeps its log pipe open until it is stopped.

    read_line has to block rather than return "" immediately, or the session's
    log pump would see EOF and treat a healthy tunnel as dead.
    """

    def __init__(self, lines=(), die_immediately=False):
        self.ifname = "tap0"
        self.vpn_ip = "10.219.12.44"
        self.stopped = False
        self.alive = not die_immediately
        self._lines = list(lines)
        self._closed = threading.Event()
        if die_immediately:
            self._closed.set()

    def stop(self, timeout=10):
        self.stopped = True
        self.alive = False
        self._closed.set()

    def poll(self):
        return None if self.alive else 0

    def read_line(self):
        if self._lines:
            return self._lines.pop(0)
        self._closed.wait(2)
        return ""


class FakeApi:
    """Just enough Talk2M for the session, recording the order of calls."""

    def __init__(self, online_after=0, connect_error=None):
        self.calls = []
        self.online_after = online_after
        self.connect_error = connect_error
        self.startup = {"accountPublicInfo": {"name": "Acme"}, "deviceInfos": [DEVICE]}
        self._polls = 0

    def find_device(self, name_or_id):
        self.calls.append(("find_device", name_or_id))
        for device in self.startup["deviceInfos"]:
            if str(device["id"]) == str(name_or_id) or device["name"] == name_or_id:
                return device
        raise Talk2MError("no device named %r" % (name_or_id,))

    def vpn_endpoints(self, device_id):
        self.calls.append(("vpn_endpoints", device_id))
        return ENDPOINTS

    def certificate(self):
        self.calls.append(("certificate", None))
        return {"ca": "CA", "cert": "CERT", "pvk": "KEY"}

    def user_connection(self):
        self._polls += 1
        return {"connectionStatus": 3 if self._polls > self.online_after else 2}

    def connect_device(self, device_id):
        self.calls.append(("connect_device", device_id))
        if self.connect_error:
            raise self.connect_error
        return {"vpnIp": "10.219.12.30"}

    def disconnect_device(self, device_id):
        self.calls.append(("disconnect_device", device_id))

    def close_user_tunnel(self):
        self.calls.append(("close_user_tunnel", None))


def make_session(api, local_nets=None, tunnel=None, **kwargs):
    tunnels = []
    routes = []

    def tunnel_starter(binary, workdir, on_line):
        started = tunnel or FakeTunnel()
        tunnels.append(started)
        return started

    def route_applier(action, net, via, dev):
        routes.append((action, str(net), via, dev))

    events = []
    session = ConnectSession(
        api,
        on_event=events.append,
        tunnel_starter=tunnel_starter,
        route_applier=route_applier,
        local_nets=local_nets if local_nets is not None else [],
        workdir_factory=lambda: "/tmp/catchfree-test",
        openvpn_binary="/usr/sbin/openvpn",
        cert_writer=lambda workdir, cert, endpoint, binary: None,
        cleanup=lambda workdir: None,
        poll_interval=0,
        **kwargs
    )
    return session, events, tunnels, routes


class ConnectTests(unittest.TestCase):
    def test_happy_path_walks_the_five_steps_in_order(self):
        api = FakeApi()
        session, events, _tunnels, routes = make_session(api)
        status = session.connect(1)
        self.assertEqual(session.state, State.CONNECTED)
        self.assertEqual(
            [e.step for e in events if e.status == "ok"],
            ["endpoint", "tunnel", "registered", "device", "route"],
        )
        self.assertEqual(status["device"]["name"], "MACHINE-042")
        self.assertEqual(status["gateway"], "10.219.12.30")
        self.assertEqual(status["ifname"], "tap0")
        self.assertEqual(routes, [("add", "192.168.77.0/24", "10.219.12.30", "tap0")])

    def test_accepts_a_device_name(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = make_session(api)
        session.connect("MACHINE-042")
        self.assertIn(("connect_device", 1), api.calls)

    def test_waits_until_catchfree_sees_the_tunnel(self):
        api = FakeApi(online_after=3)
        session, _events, _tunnels, _routes = make_session(api)
        session.connect(1)
        self.assertEqual(session.state, State.CONNECTED)

    def test_gives_up_if_catchfree_never_sees_the_tunnel(self):
        api = FakeApi(online_after=10 ** 6)
        session, events, tunnels, _routes = make_session(api, poll_timeout=0.01)
        with self.assertRaises(Talk2MError):
            session.connect(1)
        self.assertEqual(session.state, State.IDLE)
        self.assertTrue(tunnels[0].stopped, "the tunnel must not be left running")
        self.assertIn(("registered", "fail"), [(e.step, e.status) for e in events])

    def test_a_failing_connect_device_still_closes_the_tunnel(self):
        api = FakeApi(connect_error=Talk2MError("The Ewon is offline."))
        session, _events, tunnels, _routes = make_session(api)
        with self.assertRaises(Talk2MError):
            session.connect(1)
        # connectDevice never succeeded, so there is nothing to disconnect --
        # but the tunnel we opened is ours to clean up.
        self.assertNotIn(("disconnect_device", 1), api.calls)
        self.assertTrue(tunnels[0].stopped)
        self.assertEqual(session.state, State.IDLE)

    def test_a_failing_route_disconnects_the_device_it_already_connected(self):
        api = FakeApi()
        session, _events, tunnels, _routes = make_session(api)

        def exploding_route(action, net, via, dev):
            if action == "add":
                raise Talk2MError("route add failed: RTNETLINK answers: File exists")

        session._route = exploding_route
        with self.assertRaises(Talk2MError):
            session.connect(1)
        self.assertIn(("disconnect_device", 1), api.calls)
        self.assertIn(("close_user_tunnel", None), api.calls)
        self.assertTrue(tunnels[0].stopped)

    def test_overlapping_lan_falls_back_to_host_routes(self):
        api = FakeApi()
        session, events, _tunnels, routes = make_session(
            api, local_nets=[ipaddress.IPv4Network("192.168.77.0/24")]
        )
        status = session.connect(1)
        self.assertEqual(routes, [("add", "192.168.77.1/32", "10.219.12.30", "tap0")])
        self.assertEqual(status["routeMode"], "hosts")
        route_event = [e for e in events if e.step == "route" and e.status == "ok"][0]
        self.assertIn("overlaps", route_event.message)

    def test_device_without_a_lan_still_connects(self):
        api = FakeApi()
        api.startup["deviceInfos"] = [dict(DEVICE, lanIp=None, subnetMask=None)]
        session, _events, _tunnels, routes = make_session(api)
        status = session.connect(1)
        self.assertEqual(routes, [])
        self.assertEqual(status["routeMode"], "none")


class DisconnectTests(unittest.TestCase):
    def test_tears_down_in_the_documented_order(self):
        api = FakeApi()
        session, _events, tunnels, routes = make_session(api)
        session.connect(1)
        api.calls.clear()
        session.disconnect()
        self.assertEqual(
            [name for name, _arg in api.calls],
            ["disconnect_device", "close_user_tunnel"],
        )
        self.assertEqual(routes[-1][0], "del")
        self.assertTrue(tunnels[0].stopped)
        self.assertEqual(session.state, State.IDLE)

    def test_is_idempotent(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = make_session(api)
        session.connect(1)
        session.disconnect()
        session.disconnect()
        self.assertEqual(session.state, State.IDLE)

    def test_disconnecting_when_never_connected_does_nothing(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = make_session(api)
        session.disconnect()
        self.assertEqual(api.calls, [])


class TunnelDeathTests(unittest.TestCase):
    def test_openvpn_exiting_tears_the_connection_down(self):
        # Nothing reads openvpn's stdout after startup unless the session pumps
        # it, and a full pipe buffer would hang openvpn on a long tunnel.
        api = FakeApi()
        session, events, _tunnels, routes = make_session(
            api, tunnel=FakeTunnel(die_immediately=True))
        session.connect(1)
        deadline = time.time() + 2
        while session.state != State.IDLE and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(session.state, State.IDLE)
        self.assertIn(("tunnel", "fail"), [(e.step, e.status) for e in events])
        self.assertIn(("disconnect_device", 1), api.calls)
        self.assertEqual(routes[-1][0], "del")

    def test_log_lines_become_events(self):
        api = FakeApi()
        session, events, _tunnels, _routes = make_session(
            api, tunnel=FakeTunnel(lines=["Wed Sep  3 peer info: IV_VER=2.6.9\n"]))
        session.connect(1)
        deadline = time.time() + 2
        while not any(e.step == "log" for e in events) and time.time() < deadline:
            time.sleep(0.01)
        session.disconnect()
        self.assertTrue(any("IV_VER" in e.message for e in events if e.step == "log"))


class StatusTests(unittest.TestCase):
    def test_idle_status_has_no_device(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = make_session(api)
        self.assertEqual(session.status()["state"], State.IDLE)
        self.assertIsNone(session.status()["device"])

    def test_connected_status_reports_the_routes_as_strings(self):
        api = FakeApi()
        session, _events, _tunnels, _routes = make_session(api)
        session.connect(1)
        self.assertEqual(session.status()["routes"], ["192.168.77.0/24"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_session -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.session'`

- [ ] **Step 3: Write `catchfree/session.py`**

```python
"""The connect sequence, as a state machine that narrates itself.

PROTOCOL.md section 3 is the specification. Everything that touches the
network or the route table is injectable, so the sequence can be tested
without root, openvpn or Talk2M.
"""

import ipaddress
import os
import shutil
import tempfile
import threading
import time
from typing import NamedTuple

from . import vpn
from .errors import Talk2MError
from .protocol import STATUS_ONLINE


class State:
    IDLE = "idle"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTING = "disconnecting"


STEPS = ("endpoint", "tunnel", "registered", "device", "route")


class Event(NamedTuple):
    step: str        # one of STEPS, or "log"
    status: str      # "start", "ok", "fail"
    message: str
    detail: str = ""


def _default_workdir():
    workdir = tempfile.mkdtemp(prefix="catchfree-", dir="/run" if os.path.isdir("/run") else None)
    os.chmod(workdir, 0o700)
    return workdir


def _default_cleanup(workdir):
    for name in ("ca.crt", "client.crt", "client.key", "catchfree.ovpn"):
        try:
            os.unlink(os.path.join(workdir, name))
        except OSError:
            pass
    shutil.rmtree(workdir, ignore_errors=True)


class ConnectSession:
    """One user tunnel and at most one connected device.

    Talk2M allows a user one device at a time, so this holds a single
    connection. Several sessions need several Talk2M users.
    """

    def __init__(self, api, on_event=None, tunnel_starter=None, route_applier=None,
                 local_nets=None, workdir_factory=None, openvpn_binary=None,
                 cert_writer=None, cleanup=None, poll_interval=0.25, poll_timeout=60,
                 tunnel_timeout=60):
        self.api = api
        self.state = State.IDLE
        self._on_event = on_event or (lambda event: None)
        self._start_tunnel = tunnel_starter or vpn.start_openvpn
        self._route = route_applier or vpn.route
        self._local_nets = local_nets
        self._workdir_factory = workdir_factory or _default_workdir
        self._openvpn_binary = openvpn_binary
        self._write_certs = cert_writer or vpn.write_session_files
        self._cleanup = cleanup or _default_cleanup
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout
        self._tunnel_timeout = tunnel_timeout

        self._device = None
        self._tunnel = None
        self._workdir = None
        self._gateway = None
        self._routes = []
        self._route_mode = "none"
        self._conflict = None
        self._connected_device_id = None
        self._since = None
        # Teardown can be entered from the caller's thread (disconnect) or from
        # the log pump (openvpn died). Reentrant, because _connect's failure
        # path tears down while already holding it.
        self._lock = threading.RLock()
        self._pump = None

    # -- events

    def _emit(self, step, status, message, detail=""):
        self._on_event(Event(step, status, message, detail))

    # -- public

    def status(self):
        return {
            "state": self.state,
            "device": self._device,
            "gateway": self._gateway,
            "ifname": self._tunnel.ifname if self._tunnel else None,
            "vpnIp": self._tunnel.vpn_ip if self._tunnel else None,
            "routes": [str(net) for net in self._routes],
            "routeMode": self._route_mode,
            "conflict": str(self._conflict) if self._conflict else None,
            "since": self._since,
        }

    def connect(self, device_id):
        with self._lock:
            if self.state != State.IDLE:
                raise Talk2MError("already connected to %s"
                                  % (self._device or {}).get("name"))
            self.state = State.CONNECTING
            try:
                return self._connect(device_id)
            except Exception:
                self._teardown()
                self.state = State.IDLE
                raise

    def disconnect(self):
        with self._lock:
            if self.state == State.IDLE:
                return
            self.state = State.DISCONNECTING
            self._teardown()
            self.state = State.IDLE

    # -- the sequence

    def _connect(self, device_id):
        device = self.api.find_device(device_id)
        self._device = device

        self._emit("endpoint", "start", "Choosing a VPN endpoint")
        endpoint_info = self.api.vpn_endpoints(device["id"])
        endpoint = vpn.pick_endpoint(endpoint_info)
        proto = "udp" if endpoint["protocol"] == 0 else "tcp"
        self._emit("endpoint", "ok", "%s:%s/%s" % (
            endpoint["hostname"] or endpoint["ip"], endpoint["port"], proto),
            endpoint_info.get("name") or "")

        self._emit("tunnel", "start", "Bringing the tunnel up")
        binary = self._openvpn_binary or vpn.find_openvpn()
        cert = (self.api.startup or {}).get("userCertificate") or self.api.certificate()
        self._workdir = self._workdir_factory()
        self._write_certs(self._workdir, cert, endpoint, binary)
        self._tunnel = self._start_tunnel(
            binary, self._workdir,
            lambda line: self._emit("log", "ok", line),
        )
        self._emit("tunnel", "ok", "%s = %s" % (self._tunnel.ifname, self._tunnel.vpn_ip))

        self._emit("registered", "start", "Waiting for Talk2M to see the tunnel")
        self._wait_until_registered()
        self._emit("registered", "ok", "Talk2M sees the tunnel")

        self._emit("device", "start", "Connecting %s" % device["name"])
        info = self.api.connect_device(device["id"])
        self._connected_device_id = device["id"]
        self._gateway = info["vpnIp"]
        self._emit("device", "ok", "%s is at %s" % (device["name"], self._gateway))

        self._apply_routes(device)

        self._since = time.time()
        self.state = State.CONNECTED
        self._start_pump()
        return self.status()

    def _start_pump(self):
        """Drain openvpn's output for the life of the tunnel.

        Two jobs: turn log lines into events, and notice when openvpn exits.
        Without this nothing reads the pipe after startup, and openvpn blocks
        once the buffer fills -- which on a long tunnel looks like a freeze.
        """
        tunnel = self._tunnel

        def pump():
            while True:
                line = tunnel.read_line()
                if not line:
                    break
                self._emit("log", "ok", line.rstrip())
            self._on_tunnel_exit(tunnel)

        self._pump = threading.Thread(target=pump, name="catchfree-openvpn", daemon=True)
        self._pump.start()

    def _on_tunnel_exit(self, tunnel):
        with self._lock:
            if self._tunnel is not tunnel or self.state != State.CONNECTED:
                return  # we are already tearing this down on purpose
            self._emit("tunnel", "fail", "openvpn exited (rc=%s)" % tunnel.poll())
            self.state = State.DISCONNECTING
            self._teardown()
            self.state = State.IDLE

    def _wait_until_registered(self):
        deadline = time.time() + self._poll_timeout
        while time.time() < deadline:
            if self.api.user_connection().get("connectionStatus") == STATUS_ONLINE:
                return
            time.sleep(self._poll_interval)
        self._emit("registered", "fail", "Talk2M never reported our tunnel as online")
        raise Talk2MError(
            "Talk2M never reported our user tunnel as online. The tunnel is up "
            "locally but Talk2M has not registered it."
        )

    def _apply_routes(self, device):
        lan_ip, mask = device.get("lanIp"), device.get("subnetMask")
        if not (lan_ip and mask):
            self._route_mode = "none"
            self._emit("route", "ok",
                       "No LAN configured on the device; only %s is reachable" % self._gateway)
            return

        self._emit("route", "start", "Routing the machine LAN")
        lan_net = ipaddress.IPv4Network("%s/%s" % (lan_ip, mask), strict=False)
        local_nets = self._local_nets if self._local_nets is not None else vpn.local_networks()
        plan = vpn.plan_routes(lan_net, lan_ip, local_nets, self._lan_device_ips(device))
        for net in plan.nets:
            self._route("add", net, self._gateway, self._tunnel.ifname)
            self._routes.append(net)
        self._route_mode = plan.mode
        self._conflict = plan.conflict
        if plan.mode == "hosts":
            self._emit("route", "ok",
                       "%s overlaps a network you are already on; routed %d host(s) instead"
                       % (lan_net, len(plan.nets)),
                       ", ".join(str(net) for net in plan.nets))
        else:
            self._emit("route", "ok", "%s via %s" % (lan_net, self._gateway))

    @staticmethod
    def _lan_device_ips(device):
        """Known hosts behind the Ewon, when the caller has attached them.

        Filled from Device.getLanDeviceInfos by whoever built the device dict;
        absent is fine, it just means the host-route fallback reaches the Ewon
        only.
        """
        return [d.get("ip") for d in (device.get("lanDevices") or []) if d.get("ip")]

    # -- teardown, in the order PROTOCOL.md section 3 step 8 gives

    def _teardown(self):
        for net in self._routes:
            try:
                self._route("del", net, self._gateway, self._tunnel.ifname if self._tunnel else None)
            except Exception as exc:
                self._emit("route", "fail", "could not remove route %s: %s" % (net, exc))
        self._routes = []

        if self._connected_device_id is not None:
            try:
                self.api.disconnect_device(self._connected_device_id)
                self.api.close_user_tunnel()
            except Talk2MError as exc:
                self._emit("device", "fail", "teardown warning: %s" % exc)
            self._connected_device_id = None

        if self._tunnel is not None:
            self._tunnel.stop()
            self._tunnel = None
        # Deliberately not joined: the pump may be blocked in read_line and is
        # about to see EOF, and joining while holding the lock it needs would
        # deadlock. It exits on its own, and finds _tunnel already None.
        self._pump = None

        if self._workdir is not None:
            self._cleanup(self._workdir)
            self._workdir = None

        self._device = None
        self._gateway = None
        self._route_mode = "none"
        self._conflict = None
        self._since = None
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_session -v`
Expected: PASS, 15 tests. The two `TunnelDeathTests` involve threads — if either hangs rather
than fails, the pump is holding `_lock` while the main thread waits on it, which means `_teardown`
grew a `join`.

**Amendments from review.** The code above is the starting point; review found five defects in it,
all fixed in `fef7e0d` and `c4281e1`. The shipped `catchfree/session.py` is authoritative. What changed
and why, so none of it gets undone later:

1. **`_teardown` catches `Exception`, not `Talk2MError`.** `protocol.py` wraps only
   `xmlrpc.client.Fault`; `OSError`, `ssl.SSLError` and `ProtocolError` arrive raw — and teardown is
   exactly when the link is likely broken. As written, a connection reset left openvpn running and
   the OpenVPN private key on disk, and wedged the session in `DISCONNECTING`.
2. **`disconnectDevice` and `closeUserTunnel` get separate `try` blocks.** `PROTOCOL.md` §3 step 8
   needs both; a device that is already gone must not cost us the user tunnel, which would otherwise
   stay registered on the account.
3. **`status()` takes the lock and binds the tunnel once.** It was the only public method not
   holding it, and it read `self._tunnel` twice per field — the pump nulls that attribute during
   teardown, so a polling front-end could hit `AttributeError`. It also returns a copy of the device
   dict, which is otherwise the same object `Talk2M.startup["deviceInfos"]` holds.
4. **`_emit` guards the listener callback.** An exception in a front-end handler ran on the pump
   thread and killed it, after which nothing drained openvpn's stdout — reintroducing the exact
   freeze the pump exists to prevent.
5. **`_wait_until_registered` checks the tunnel first, before Talk2M's view of it.** Talk2M's status
   lags reality by seconds, so it can report the tunnel online after our openvpn has exited; testing
   its view first meant proceeding to `connectDevice`, which acts on real hardware and disconnects
   whoever else is on that Talk2M user. `tunnel_timeout` was also dropped — accepted, stored, never
   read.

The tests moved onto a `SessionTestCase` base whose `make_session` registers
`self.addCleanup(session.disconnect)`, so a finished test's fixtures are no longer mutable by a
surviving pump thread for two seconds.

A second review round found three more, fixed in `aaceeec`:

6. **`Tunnel.stop()` gets its own `try`.** It was the last unguarded call in `_teardown`, and it
   gates removing the private key: `Popen.send_signal` swallows `ProcessLookupError` but not
   `PermissionError`, which is what an unprivileged parent gets when openvpn was started through
   sudo or pkexec — the arrangement phase 2 builds. Worse, amendment 1's `finally` made that failure
   silent, so a retry of `disconnect()` returned immediately and left openvpn unreachable.
7. **`status()` no longer takes the lock.** `connect()` holds it for the whole sequence, so a
   front-end polling during a connect blocked for up to `poll_timeout`, and a listener that waited
   on another thread calling `status()` deadlocked by lock inversion. `_publish()` writes an
   immutable snapshot under the lock at every transition; `status()` returns a copy of it. Any new
   state transition must call `_publish()` or the snapshot goes stale.
8. **The tunnel-death ordering is now pinned by a test.** `test_a_dead_tunnel_stops_us_before_connect_device`
   uses a Talk2M fake that reports online immediately, so it fails if the checks are swapped back —
   verified by swapping them and watching it fail. The previous test used a fake that never reported
   online, making the two orders indistinguishable.

- [ ] **Step 5: Commit**

```bash
git add catchfree/session.py tests/test_session.py
git commit -m "Add ConnectSession, the connect sequence as a state machine

Emits an event per step so front-ends can show progress without knowing the
protocol, and guarantees teardown runs in the order PROTOCOL.md gives even
when a step fails halfway. Phase 2's daemon reuses this unchanged.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 6: The dump collector

**Files:**
- Create: `catchfree/dump.py`
- Test: `tests/test_dump.py`
- Reference: `catchfree.py:372-490`

**Interfaces:**
- Consumes: `catchfree.protocol.Talk2M`.
- Produces: `json_default(obj)`; `collect(api, account, user, full=False, include_config=False,
  language="en") -> dict`.

- [ ] **Step 1: Write the failing tests**

`tests/test_dump.py`:

```python
import unittest

from catchfree.dump import collect

CERT = {"ca": "CA-PEM", "cert": "CERT-PEM", "pvk": "-----BEGIN PRIVATE KEY-----"}


class FakeNamespace:
    def __init__(self, failures):
        self.failures = failures

    def __getattr__(self, method):
        if method in self.failures:
            def boom(*args):
                raise RuntimeError(self.failures[method])
            return boom

        def ok(*args):
            return {"method": method}
        return ok


class FakeApi:
    def __init__(self, failures=None):
        self.failures = failures or {}
        self.server = "example.test"
        self.token = "tok"
        self.user_id = 77
        self.startup = {
            "token": "tok",
            "userCertificate": CERT,
            "loggedUserInfo": {"id": 77},
            "deviceInfos": [{"id": 1, "name": "MACHINE-042"}],
            "DeviceConnectionInfos": [{"deviceId": 1, "vpnIp": "10.0.0.5",
                                       "connectionStatus": 3}],
        }

    def api(self, remote_class):
        return FakeNamespace(self.failures)

    @staticmethod
    def _call(fn, *args):
        return fn(*args)


class RedactionTests(unittest.TestCase):
    def test_the_private_key_never_reaches_the_output(self):
        out = collect(FakeApi(), account="Acme", user="bob")
        blob = repr(out)
        self.assertNotIn("BEGIN PRIVATE KEY", blob)
        self.assertNotIn("CERT-PEM", blob)
        self.assertIn("_redacted", out["session"]["userCertificate"])

    def test_the_original_startup_dict_is_not_mutated(self):
        api = FakeApi()
        collect(api, account="Acme", user="bob")
        self.assertEqual(api.startup["userCertificate"], CERT)


class CollectionTests(unittest.TestCase):
    def test_connection_info_is_attached_to_each_device(self):
        out = collect(FakeApi(), account="Acme", user="bob")
        self.assertEqual(out["devices"][0]["connection"]["vpnIp"], "10.0.0.5")

    def test_meta_describes_the_run(self):
        out = collect(FakeApi(), account="Acme", user="bob")
        self.assertEqual(out["meta"]["account"], "Acme")
        self.assertEqual(out["meta"]["deviceCount"], 1)
        self.assertIn("generated", out["meta"])

    def test_a_role_gated_call_is_recorded_not_fatal(self):
        # Most account-level calls fault for a plain user; a partial dump beats
        # an exception.
        out = collect(FakeApi(failures={"getInfo": "AccessDenied"}), account="Acme", user="bob")
        self.assertIn("_error", out["accountDetail"]["info"])
        self.assertIn("AccessDenied", out["accountDetail"]["info"]["_error"])
        self.assertNotIn("_error", out["accountDetail"]["publicInfo"])

    def test_per_device_calls_are_opt_in(self):
        plain = collect(FakeApi(), account="Acme", user="bob")
        self.assertNotIn("detail", plain["devices"][0])
        full = collect(FakeApi(), account="Acme", user="bob", full=True)
        self.assertIn("vpnEndpoints", full["devices"][0]["detail"])

    def test_ewon_configuration_needs_both_flags(self):
        full = collect(FakeApi(), account="Acme", user="bob", full=True)
        self.assertNotIn("ewonConfiguration", full["devices"][0]["detail"])
        both = collect(FakeApi(), account="Acme", user="bob", full=True, include_config=True)
        self.assertIn("ewonConfiguration", both["devices"][0]["detail"])


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_dump -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.dump'`

- [ ] **Step 3: Write `catchfree/dump.py`**

Move `catchfree.py:372-483` (`_json_default`, `_collect`, and the body of `cmd_dump` up to but
not including the JSON serialisation, which stays in the CLI). Signature and the two changes:

```python
"""Everything the API will tell us, collected into one JSON-able dict.

Many of these calls are role-gated -- an account admin sees all of it, a plain
user faults on the account-level ones -- so each is recorded independently and
a fault becomes an _error entry rather than the end of the dump.
"""

import copy
import datetime


def json_default(obj):
    if isinstance(obj, datetime.datetime):
        return obj.isoformat()
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", "replace")
    return str(obj)


def _collect(target, key, call, fn, *args):
    """Run one API call into target[key]; record the fault instead of aborting."""
    try:
        target[key] = call(fn, *args)
    except Exception as exc:
        target[key] = {"_error": str(exc)}


def collect(api, account, user, full=False, include_config=False, language="en"):
    token, call = api.token, api._call

    startup = copy.deepcopy(api.startup)
    # StartupInfo carries the OpenVPN client identity, private key included.
    if startup.get("userCertificate"):
        startup["userCertificate"] = {"_redacted": "contains the VPN private key (pvk)"}
```

From here the body is `catchfree.py:400-483` moved verbatim — the `devices`/`device_ids`/
`connections` setup, the `out` dict, and every `_collect(...)` call in `accountDetail`,
`organisation`, `fleet`, `network` and the `if full:` block — with exactly these substitutions and
nothing else changed:

| in the original | here |
|---|---|
| `args.language` | `language` |
| `args.full` | `full` |
| `args.include_config` | `include_config` |
| `args.account` | `account` |
| `args.user` | `user` |

Then drop the JSON serialisation and output (`:484-490`, which moves to the CLI in Task 9) and end
the function with:

```python
    return out
```

**Two changes from the original that the tests pin:**
- `copy.deepcopy(api.startup)` rather than `dict(api.startup)` — the shallow copy left the caller's
  `userCertificate` reachable and redacted the copy only by rebinding one key, which is correct today
  but breaks the moment anything else copies `startup`. The deep copy makes redaction unconditional.
- `devices` is read from the redacted `startup`, so the returned `devices` list is the copy, not the
  live `api.startup["deviceInfos"]`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_dump -v`
Expected: PASS, 7 tests.

- [ ] **Step 5: Commit**

```bash
git add catchfree/dump.py tests/test_dump.py
git commit -m "Extract the dump collector, with redaction under test

Deep-copies StartupInfo before redacting so the private key cannot leak
through an aliased dict, and pins that with a test that greps the whole
output for the key material.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 7: The Backend interface and DirectBackend

**Files:**
- Create: `catchfree/backend.py`
- Test: `tests/test_direct_backend.py`

**Interfaces:**
- Consumes: `catchfree.protocol.Talk2M`, `catchfree.session.ConnectSession`, `catchfree.dump.collect`.
- Produces: `LoginResult(status: str, fleet: list, two_step: Optional[dict])` where `status` is
  `"ok"` or `"two_step_required"`; `Backend` ABC with `login(account, user, password,
  sms_code=None, send_sms=False) -> LoginResult`, `fleet() -> list`, `connect(device_id) -> dict`,
  `disconnect() -> None`, `status() -> dict`, `logs(limit=200) -> list`, `subscribe(callback) ->
  None`, `dump(**kwargs) -> dict`, `logout() -> None`; `DirectBackend(server=None,
  api_factory=None, session_factory=None)`.

Note the argument orders differ by design and must not be transposed: `Backend.login` takes
`(account, user, password)`, `Talk2M.login` takes `(user, password, account)`. `FakeApi` records
what it was passed so a transposition fails a test rather than only failing against production.

`fleet()` returns a list of dicts shaped `{"id", "name", "sn", "description", "lanIp",
"subnetMask", "vpnIp", "status"}` where `status` is one of `disabled`, `offline`, `online`, `waking`,
`approval`, `unknown` — the same mapping `cmd_list` prints today, moved here so both front-ends and
both backends agree on it.

- [ ] **Step 1: Write the failing tests**

`tests/test_direct_backend.py`:

```python
import copy
import unittest

from catchfree.backend import DirectBackend, LoginResult

STARTUP = {
    "token": "tok",
    "loggedUserInfo": {"id": 77},
    "accountPublicInfo": {"name": "Acme"},
    "deviceInfos": [
        {"id": 1, "name": "MACHINE-042", "sn": "1904-0031",
         "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"},
        {"id": 2, "name": "PUMP-7", "sn": "1904-0032",
         "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0"},
    ],
    "DeviceConnectionInfos": [
        {"deviceId": 1, "vpnIp": "10.0.0.5", "connectionStatus": 3},
        {"deviceId": 2, "vpnIp": None, "connectionStatus": 2},
    ],
}


class FakeApi:
    def __init__(self, response=None):
        # Deep copy: STARTUP is module-level, and test_sorted_by_name_case_insensitively
        # appends to startup["deviceInfos"]. Sharing it by reference lets that mutation
        # leak into LoginTests, which unittest runs afterwards (classes run alphabetically),
        # where it fails an unrelated assertion about the fleet's length.
        self.response = copy.deepcopy(response if response is not None else STARTUP)
        self.startup = None
        self.token = None
        self.user_id = None
        self.logged_out = False
        self.login_args = None

    def login(self, user, password, account, sms_code=None, send_sms=False):
        self.login_args = {"user": user, "password": password, "account": account,
                           "sms_code": sms_code, "send_sms": send_sms}
        if self.response.get("twoStepAuthenticationInfo"):
            return self.response
        self.startup = self.response
        self.token = self.response["token"]
        self.user_id = self.response["loggedUserInfo"]["id"]
        return self.response

    def logout(self):
        self.logged_out = True


class FakeSession:
    def __init__(self, api, on_event=None):
        self.api = api
        self.on_event = on_event
        self.connected = None
        self.disconnected = False

    def connect(self, device_id):
        self.connected = device_id
        if self.on_event:
            self.on_event(_event("device", "ok", "connected"))
        return {"state": "connected", "device": {"id": device_id}}

    def disconnect(self):
        self.disconnected = True

    def status(self):
        return {"state": "connected" if self.connected else "idle"}


def _event(step, status, message):
    from catchfree.session import Event
    return Event(step, status, message)


def make_backend(response=None):
    api = FakeApi(response)
    sessions = []

    def session_factory(the_api, on_event):
        session = FakeSession(the_api, on_event)
        sessions.append(session)
        return session

    backend = DirectBackend(api_factory=lambda server: api, session_factory=session_factory)
    return backend, api, sessions


class LoginTests(unittest.TestCase):
    def test_returns_the_fleet_on_success(self):
        backend, _api, _sessions = make_backend()
        result = backend.login("Acme", "bob", "hunter2")
        self.assertIsInstance(result, LoginResult)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.fleet), 2)

    def test_two_step_is_reported_not_raised(self):
        challenge = {"twoStepAuthenticationInfo": {"remainingAttemptCount": 2,
                                                   "primaryPhoneNumberTail": "42"}}
        backend, _api, _sessions = make_backend(challenge)
        result = backend.login("Acme", "bob", "hunter2")
        self.assertEqual(result.status, "two_step_required")
        self.assertEqual(result.two_step["primaryPhoneNumberTail"], "42")
        self.assertEqual(result.fleet, [])

    def test_credentials_reach_the_protocol_layer_in_the_right_order(self):
        # Backend.login takes (account, user, password); Talk2M.login takes
        # (user, password, account). Transposing them fails only against
        # production, where a wrong account name is a real failed login.
        backend, api, _sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(
            api.login_args,
            {"account": "Acme", "user": "bob", "password": "hunter2",
             "sms_code": None, "send_sms": False},
        )

    def test_the_two_factor_arguments_are_forwarded(self):
        backend, api, _sessions = make_backend()
        backend.login("Acme", "bob", "hunter2", sms_code="123456", send_sms=True)
        self.assertEqual(api.login_args["sms_code"], "123456")
        self.assertTrue(api.login_args["send_sms"])


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.backend, self.api, _sessions = make_backend()
        self.backend.login("Acme", "bob", "hunter2")

    def test_rows_carry_status_and_connection_info(self):
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["MACHINE-042"]["status"], "online")
        self.assertEqual(rows["MACHINE-042"]["vpnIp"], "10.0.0.5")
        self.assertEqual(rows["PUMP-7"]["status"], "offline")
        self.assertIsNone(rows["PUMP-7"]["vpnIp"])

    def test_sorted_by_name_case_insensitively(self):
        self.api.startup["deviceInfos"].append(
            {"id": 3, "name": "aaa-first", "lanIp": None, "subnetMask": None})
        self.assertEqual([row["name"] for row in self.backend.fleet()],
                         ["aaa-first", "MACHINE-042", "PUMP-7"])

    def test_unknown_status_code_does_not_explode(self):
        self.api.startup["DeviceConnectionInfos"] = [{"deviceId": 1, "connectionStatus": 99}]
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["MACHINE-042"]["status"], "unknown")


class ConnectTests(unittest.TestCase):
    def test_connect_delegates_to_the_session(self):
        backend, _api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        self.assertEqual(sessions[0].connected, 1)

    def test_events_reach_subscribers(self):
        backend, _api, _sessions = make_backend()
        seen = []
        backend.subscribe(seen.append)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        self.assertEqual([e.step for e in seen], ["device"])

    def test_logs_keep_recent_events(self):
        backend, _api, _sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        self.assertEqual(len(backend.logs()), 1)

    def test_connect_without_logging_in_is_refused(self):
        from catchfree.errors import Talk2MError
        backend, _api, _sessions = make_backend()
        with self.assertRaises(Talk2MError):
            backend.connect(1)


class LogoutTests(unittest.TestCase):
    def test_disconnects_then_logs_out(self):
        backend, api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.logout()
        self.assertTrue(sessions[0].disconnected)
        self.assertTrue(api.logged_out)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_direct_backend -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.backend'`

- [ ] **Step 3: Write `catchfree/backend.py`**

```python
"""The seam every front-end programs against.

Three implementations: DirectBackend does the work in this process (and needs
root to connect), ServiceBackend will talk to the daemon over a socket in
phase 2, FakeBackend answers from canned data so the GUI can be built without
touching production Talk2M.
"""

import abc
import collections
from typing import List, NamedTuple, Optional

from . import dump as dump_module
from .errors import Talk2MError
from .protocol import Talk2M
from .session import ConnectSession

STATUS_NAMES = {1: "disabled", 2: "offline", 3: "online", 4: "waking", 5: "approval"}
LOG_LIMIT = 500


class LoginResult(NamedTuple):
    status: str                    # "ok" or "two_step_required"
    fleet: List[dict]
    two_step: Optional[dict] = None


def fleet_rows(startup):
    """StartupInfo -> the fleet as both front-ends want to show it."""
    connections = {c["deviceId"]: c
                   for c in (startup.get("DeviceConnectionInfos") or [])}
    rows = []
    for device in startup.get("deviceInfos") or []:
        info = connections.get(device["id"], {})
        rows.append({
            "id": device["id"],
            "name": device["name"],
            "sn": device.get("sn"),
            "description": device.get("description"),
            "lanIp": device.get("lanIp"),
            "subnetMask": device.get("subnetMask"),
            "vpnIp": info.get("vpnIp"),
            "status": STATUS_NAMES.get(info.get("connectionStatus"), "unknown"),
        })
    return sorted(rows, key=lambda row: row["name"].lower())


class Backend(abc.ABC):
    @abc.abstractmethod
    def login(self, account, user, password, sms_code=None, send_sms=False):
        """-> LoginResult."""

    @abc.abstractmethod
    def fleet(self):
        """-> list of fleet rows."""

    @abc.abstractmethod
    def connect(self, device_id):
        """-> status dict."""

    @abc.abstractmethod
    def disconnect(self):
        """Tear the tunnel down. Idempotent."""

    @abc.abstractmethod
    def status(self):
        """-> status dict."""

    @abc.abstractmethod
    def logs(self, limit=200):
        """-> recent Events, oldest first."""

    @abc.abstractmethod
    def subscribe(self, callback):
        """Call callback(Event) for every event from now on."""

    @abc.abstractmethod
    def dump(self, **kwargs):
        """-> the full API dump as a dict."""

    @abc.abstractmethod
    def logout(self):
        """Disconnect if connected, then end the Talk2M session."""


class DirectBackend(Backend):
    """Everything in this process. Needs root to connect."""

    def __init__(self, server=None, api_factory=None, session_factory=None):
        factory = api_factory or (lambda srv: Talk2M(srv) if srv else Talk2M())
        self._api = factory(server)
        self._session_factory = session_factory or ConnectSession
        self._session = None
        self._subscribers = []
        self._log = collections.deque(maxlen=LOG_LIMIT)
        self._account = None
        self._user = None

    # -- events

    def _emit(self, event):
        self._log.append(event)
        for callback in list(self._subscribers):
            callback(event)

    def subscribe(self, callback):
        self._subscribers.append(callback)

    def logs(self, limit=200):
        return list(self._log)[-limit:]

    # -- session

    def login(self, account, user, password, sms_code=None, send_sms=False):
        info = self._api.login(user, password, account, sms_code=sms_code, send_sms=send_sms)
        two_step = info.get("twoStepAuthenticationInfo")
        if two_step:
            return LoginResult("two_step_required", [], two_step)
        self._account, self._user = account, user
        self._session = self._session_factory(self._api, on_event=self._emit)
        return LoginResult("ok", fleet_rows(info))

    def _require_session(self):
        if self._session is None:
            raise Talk2MError("not logged in")
        return self._session

    def fleet(self):
        self._require_session()
        return fleet_rows(self._api.startup)

    def connect(self, device_id):
        return self._require_session().connect(device_id)

    def disconnect(self):
        if self._session is not None:
            self._session.disconnect()

    def status(self):
        if self._session is None:
            return {"state": "idle", "device": None}
        return self._session.status()

    def dump(self, **kwargs):
        self._require_session()
        return dump_module.collect(self._api, account=self._account, user=self._user, **kwargs)

    def logout(self):
        self.disconnect()
        self._api.logout()
        self._session = None
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_direct_backend -v`
Expected: PASS, 12 tests.

- [ ] **Step 5: Commit**

```bash
git add catchfree/backend.py tests/test_direct_backend.py
git commit -m "Add the Backend interface and DirectBackend

The seam the CLI, and later the GUI and the service client, all program
against. fleet_rows moves the device-status mapping into one place so every
front-end agrees on what 'online' means.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 8: FakeBackend

**Files:**
- Modify: `catchfree/backend.py` (append)
- Test: `tests/test_fake_backend.py`

**Interfaces:**
- Consumes: `Backend`, `LoginResult`, `catchfree.session.Event`, `State`.
- Produces: `FakeBackend(delay=0.0, fail_at=None, devices=None)`; module constant `FAKE_DEVICES`.
  `fail_at` is a step name from `catchfree.session.STEPS` or `"login"`; when set, that step emits a
  `fail` event and raises `Talk2MError` with a realistic message.

This is what phase 3 builds the GUI against, so it must produce the same event sequence as the real
session, including the route-conflict variant.

- [ ] **Step 1: Write the failing tests**

`tests/test_fake_backend.py`:

```python
import unittest

from catchfree.backend import FakeBackend
from catchfree.errors import Talk2MError


class FakeBackendTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()

    def test_login_returns_a_fleet(self):
        result = self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(result.status, "ok")
        self.assertTrue(result.fleet)
        self.assertTrue(all("status" in row for row in result.fleet))

    def test_any_password_works_but_login_is_still_required(self):
        with self.assertRaises(Talk2MError):
            self.backend.connect(1)

    def test_connect_emits_the_same_five_steps_as_the_real_session(self):
        from catchfree.session import STEPS
        seen = []
        self.backend.subscribe(seen.append)
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        self.assertEqual([e.step for e in seen if e.status == "ok"], list(STEPS))

    def test_status_reflects_the_connection(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(self.backend.status()["state"], "idle")
        self.backend.connect(1)
        status = self.backend.status()
        self.assertEqual(status["state"], "connected")
        self.assertEqual(status["device"]["id"], 1)
        self.assertTrue(status["routes"])

    def test_disconnect_returns_to_idle_and_is_idempotent(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        self.backend.disconnect()
        self.backend.disconnect()
        self.assertEqual(self.backend.status()["state"], "idle")

    def test_fleet_status_updates_while_connected(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        row = [r for r in self.backend.fleet() if r["id"] == 1][0]
        self.assertEqual(row["status"], "online")
        self.assertIsNotNone(row["vpnIp"])

    def test_two_step_can_be_simulated(self):
        backend = FakeBackend(fail_at="login")
        result = backend.login("Acme", "bob", "hunter2")
        self.assertEqual(result.status, "two_step_required")
        self.assertIn("primaryPhoneNumberTail", result.two_step)
        # the code is accepted second time round
        self.assertEqual(backend.login("Acme", "bob", "hunter2", sms_code="123456").status, "ok")

    def test_failure_can_be_injected_at_any_step(self):
        for step in ("endpoint", "tunnel", "registered", "device", "route"):
            backend = FakeBackend(fail_at=step)
            backend.login("Acme", "bob", "hunter2")
            seen = []
            backend.subscribe(seen.append)
            with self.assertRaises(Talk2MError, msg="expected %s to fail" % step):
                backend.connect(1)
            self.assertEqual(seen[-1].step, step)
            self.assertEqual(seen[-1].status, "fail")
            self.assertEqual(backend.status()["state"], "idle")

    def test_a_device_whose_lan_collides_uses_host_routes(self):
        self.backend.login("Acme", "bob", "hunter2")
        status = self.backend.connect(5)  # FAKE_DEVICES[4] is the colliding one
        self.assertEqual(status["routeMode"], "hosts")
        self.assertIsNotNone(status["conflict"])

    def test_dump_is_redacted_too(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.assertNotIn("BEGIN PRIVATE KEY", repr(self.backend.dump()))


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_fake_backend -v`
Expected: FAIL — `ImportError: cannot import name 'FakeBackend'`

- [ ] **Step 3: Append `FakeBackend` to `catchfree/backend.py`**

```python
FAKE_DEVICES = [
    {"id": 1, "name": "MACHINE-042", "sn": "1904-0031", "description": "Filling line 1",
     "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0", "online": True},
    {"id": 2, "name": "PUMP-7", "sn": "1904-0032", "description": "Transfer pump",
     "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0", "online": False},
    {"id": 3, "name": "LINE-3", "sn": "1811-0007", "description": "Packaging",
     "lanIp": "192.168.3.1", "subnetMask": "255.255.255.0", "online": True},
    {"id": 4, "name": "OVEN-12", "sn": "2001-0114", "description": "Curing oven",
     "lanIp": "192.168.12.1", "subnetMask": "255.255.255.0", "online": True},
    # Deliberately on a network a laptop is likely to be on, so the host-route
    # fallback has something to trigger on in the GUI.
    {"id": 5, "name": "DRYER-2", "sn": "2001-0115", "description": "Dryer, on a colliding LAN",
     "lanIp": "192.168.1.1", "subnetMask": "255.255.255.0", "online": True},
]

_FAKE_STEP_MESSAGES = {
    "endpoint": ("Choosing a VPN endpoint", "client.vpn12.talk2m.com:1194/udp"),
    "tunnel": ("Bringing the tunnel up", "tap0 = 10.219.12.44"),
    "registered": ("Waiting for Talk2M to see the tunnel", "Talk2M sees the tunnel"),
    "device": ("Connecting the device", "the device is at 10.219.12.30"),
    "route": ("Routing the machine LAN", "routed"),
}

_FAKE_FAILURES = {
    "endpoint": "no UDP/TCP endpoint on vpn12; the 443/NAP fallback needs stunnel",
    "tunnel": "openvpn exited during startup (rc=1)",
    "registered": "Talk2M never reported our user tunnel as online",
    "device": "The Ewon is offline.",
    "route": "route add failed: RTNETLINK answers: File exists",
}


class FakeBackend(Backend):
    """Canned data and a simulated tunnel.

    Exists so the GUI can be built, demoed and screenshotted without a Talk2M
    account -- and so failure states can be looked at on demand instead of
    waiting for production to produce one.
    """

    def __init__(self, delay=0.0, fail_at=None, devices=None):
        self._delay = delay
        self._fail_at = fail_at
        self._devices = [dict(device) for device in (devices or FAKE_DEVICES)]
        self._subscribers = []
        self._log = collections.deque(maxlen=LOG_LIMIT)
        self._logged_in = False
        self._sms_sent = False
        self._connected = None
        self._status = {"state": "idle", "device": None}

    # -- events

    def _emit(self, event):
        self._log.append(event)
        for callback in list(self._subscribers):
            callback(event)

    def subscribe(self, callback):
        self._subscribers.append(callback)

    def logs(self, limit=200):
        return list(self._log)[-limit:]

    # -- session

    def login(self, account, user, password, sms_code=None, send_sms=False):
        if self._fail_at == "login" and not sms_code and not self._sms_sent:
            self._sms_sent = True
            return LoginResult("two_step_required", [], {
                "primaryPhoneNumberTail": "42",
                "remainingAttemptCount": 3,
                "isWrongTwoStepAuthenticationCode": False,
            })
        self._logged_in = True
        return LoginResult("ok", self.fleet())

    def _require_login(self):
        if not self._logged_in:
            raise Talk2MError("not logged in")

    def fleet(self):
        rows = []
        for device in self._devices:
            connected = self._connected == device["id"]
            rows.append({
                "id": device["id"],
                "name": device["name"],
                "sn": device["sn"],
                "description": device["description"],
                "lanIp": device["lanIp"],
                "subnetMask": device["subnetMask"],
                "vpnIp": "10.219.12.30" if connected else None,
                "status": "online" if device["online"] else "offline",
            })
        return sorted(rows, key=lambda row: row["name"].lower())

    def connect(self, device_id):
        self._require_login()
        device = next((d for d in self._devices if d["id"] == device_id), None)
        if device is None:
            raise Talk2MError("no device with id %r" % (device_id,))

        for step in STEPS:
            start_message, ok_message = _FAKE_STEP_MESSAGES[step]
            self._emit(Event(step, "start", start_message))
            time.sleep(self._delay)
            if self._fail_at == step:
                self._emit(Event(step, "fail", _FAKE_FAILURES[step]))
                self._connected = None
                self._status = {"state": "idle", "device": None}
                raise Talk2MError(_FAKE_FAILURES[step])
            if step == "route":
                ok_message = self._route_message(device)
            self._emit(Event(step, "ok", ok_message))

        self._connected = device_id
        collides = self._collides(device)
        lan = "%s.0/24" % device["lanIp"].rsplit(".", 1)[0]
        self._status = {
            "state": "connected",
            "device": dict(device),
            "gateway": "10.219.12.30",
            "ifname": "tap0",
            "vpnIp": "10.219.12.44",
            "routes": ["%s/32" % device["lanIp"]] if collides else [lan],
            "routeMode": "hosts" if collides else "subnet",
            "conflict": lan if collides else None,
            "since": time.time(),
        }
        return self._status

    @staticmethod
    def _collides(device):
        """The one canned device deliberately parked on a laptop-shaped subnet."""
        return device["lanIp"].startswith("192.168.1.")

    def _route_message(self, device):
        lan = "%s.0/24" % device["lanIp"].rsplit(".", 1)[0]
        if self._collides(device):
            return "%s overlaps a network you are already on; routed 1 host instead" % lan
        return "%s via 10.219.12.30" % lan

    def disconnect(self):
        self._connected = None
        self._status = {"state": "idle", "device": None}

    def status(self):
        return dict(self._status)

    def dump(self, **kwargs):
        return {
            "meta": {"account": "Acme", "user": "bob", "deviceCount": len(self._devices),
                     "source": "FakeBackend"},
            "session": {"userCertificate": {"_redacted": "contains the VPN private key (pvk)"}},
            "devices": self._devices,
        }

    def logout(self):
        self.disconnect()
        self._logged_in = False
```

Add `import time` and `from .session import STEPS, Event` to the module imports.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_fake_backend -v`
Expected: PASS, 10 tests.

- [ ] **Step 5: Run the whole suite**

Run: `python3 -m unittest discover -s tests -t . -v`
Expected: every test passes, output pristine.

**Amendments from review.** The code above is the starting point; review found three ways the fake
diverged from the backend it stands in for, all fixed in `7f161e9`. The shipped `catchfree/backend.py`
is authoritative. Every one of these is a way a GUI built against the fake would work in development
and break in the field, which is the one thing this fake exists to prevent:

1. **One status schema everywhere.** `ConnectSession.status()` always returns nine keys. The fake
   returned a bare `{"state", "device"}` until a connect succeeded, and `DirectBackend` returned that
   same bare dict until a session existed — so `status()["routes"]` raised `KeyError` in some states
   and not others. `idle_status()` now supplies the one shape both backends report when nothing is
   connected.
2. **The connecting state is observable.** The real session publishes `CONNECTING` before running the
   sequence; the fake jumped straight from idle to connected, so a spinner or a disabled button could
   never be exercised against it — despite `delay=` existing to simulate exactly that window.
3. **A second connect is refused, on state.** `ConnectSession` raises `already connected to <name>`
   whenever its state is not `IDLE`; the fake silently reassigned. The first attempt at this guard
   tested `self._connected is not None`, which only becomes true *after* a connect finishes — blind
   during exactly the `CONNECTING` window a double-click lands in. Guarding on state instead covers
   connecting, connected and disconnecting alike. Without it a reentrant connect does not merely
   interleave: it recurses until the stack runs out, which is what the test demonstrates.

The key-parity test derives its expectation from `ConnectSession(api=None).status()` rather than
hardcoding the nine names, so a future change to the real session's shape fails the fake immediately
instead of letting it drift.

A third round found the two still diverged in *when* status fields fill in — and that the real
session was the one at fault. `ConnectSession` assigned `self._device` without publishing, so
`status()["device"]` stayed `None` for the whole endpoint-and-tunnel window, up to a minute; the GUI
card that names the device it is connecting to could not have worked. Fixed in `6b5979f` by
publishing as soon as the device is resolved (this also closes the Minor logged against Task 5), and
`FakeBackend` now fills `ifname`/`vpnIp` after the tunnel step, `gateway` after the device step, and
the route fields after the route step, instead of jumping from empty to complete.

- [ ] **Step 6: Commit**

```bash
git add catchfree/backend.py tests/test_fake_backend.py
git commit -m "Add FakeBackend

Canned fleet and a simulated tunnel that emits the same event sequence as
the real session, with injectable failure at any step. Phase 3 builds the
GUI against this so no UI work touches production Talk2M.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 9: The CLI, and retiring the old file

**Files:**
- Create: `catchfree/cli.py`, `catchfree/__main__.py`
- Modify: `catchfree.py` (replace entirely with a shim)
- Test: `tests/test_cli.py`
- Reference: `catchfree.py:361-369` (`cmd_list`), `:484-490` (dump output), `:493-502`
  (`warn_if_adapter_busy`), `:584-654` (credentials, `main`)

**Interfaces:**
- Consumes: `catchfree.backend.DirectBackend`, `FakeBackend`, `catchfree.dump.json_default`.
- Produces: `DEFAULT_CREDENTIALS`, `load_credentials(path) -> dict`,
  `resolve_credentials(args, stored) -> tuple`, `build_parser() -> ArgumentParser`,
  `make_backend(name, server) -> Backend`, `main(argv=None) -> int`.

**Unchanged, and pinned by tests:** the subcommands `list`, `dump`, `connect`; every existing flag;
the `list` column layout; `dump`'s JSON on stdout with progress on stderr; exit code 0 on success and
1 on a handled error. **New:** `--backend {auto,direct,fake}` (default `auto`, which is `direct` in
this phase — `service` arrives in phase 2) and a `status` subcommand.

- [ ] **Step 1: Write the failing tests**

`tests/test_cli.py`:

```python
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from catchfree import cli


class ParserTests(unittest.TestCase):
    def test_the_three_original_subcommands_survive(self):
        parser = cli.build_parser()
        for argv in (["list"], ["dump"], ["connect", "MACHINE-042"]):
            self.assertTrue(parser.parse_args(argv).cmd)

    def test_dump_flags_survive(self):
        args = cli.build_parser().parse_args(
            ["dump", "-o", "out.json", "--full", "--include-config", "--language", "fr"])
        self.assertEqual(args.output, "out.json")
        self.assertTrue(args.full)
        self.assertTrue(args.include_config)
        self.assertEqual(args.language, "fr")

    def test_two_factor_flags_survive(self):
        args = cli.build_parser().parse_args(["--send-sms", "--sms-code", "123456", "list"])
        self.assertTrue(args.send_sms)
        self.assertEqual(args.sms_code, "123456")

    def test_a_subcommand_is_required(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args([])


class CredentialTests(unittest.TestCase):
    def test_file_is_read(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            json.dump({"account": "Acme", "user": "bob", "password": "hunter2"}, fh)
            path = fh.name
        os.chmod(path, 0o600)
        try:
            self.assertEqual(cli.load_credentials(path)["account"], "Acme")
        finally:
            os.unlink(path)

    def test_a_missing_file_is_not_an_error(self):
        self.assertEqual(cli.load_credentials("/nonexistent/catchfree.json"), {})

    def test_explicit_arguments_beat_the_file(self):
        args = cli.build_parser().parse_args(["--account", "Other", "list"])
        args.user, args.password = None, None
        account, user, password = cli.resolve_credentials(
            args, {"account": "Acme", "user": "bob", "password": "hunter2"})
        self.assertEqual(account, "Other")
        self.assertEqual(user, "bob")


class ListOutputTests(unittest.TestCase):
    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_list_prints_the_documented_columns(self):
        code, out, _err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "list"])
        self.assertEqual(code, 0)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0].split(), ["id", "name", "vpn", "ip", "lan", "status"])
        self.assertTrue(any("MACHINE-042" in line for line in lines))

    def test_login_notice_goes_to_stderr_so_dump_stays_pipeable(self):
        _code, out, err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p", "dump"])
        self.assertIn("logged in", err)
        json.loads(out)  # must parse: nothing but JSON on stdout

    def test_missing_credentials_exit_two(self):
        # The parser's defaults read CATCHFREE_* at parse time, and the developer
        # running this very likely has them exported -- clear the environment
        # or this passes only on a clean box.
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(SystemExit) as caught:
                    cli.main(["--backend", "fake", "--credentials", "/nonexistent", "list"])
        self.assertEqual(caught.exception.code, 2)

    def test_a_handled_error_exits_one(self):
        code, _out, err = self._run(
            ["--backend", "fake", "--account", "A", "--user", "u", "--password", "p",
             "connect", "NO-SUCH-DEVICE"])
        self.assertEqual(code, 1)
        self.assertIn("error:", err)


class StatusTests(unittest.TestCase):
    def test_status_reports_idle(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(["--backend", "fake", "--account", "A", "--user", "u",
                             "--password", "p", "status"])
        self.assertEqual(code, 0)
        self.assertIn("idle", out.getvalue())


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run to verify they fail**

Run: `python3 -m unittest tests.test_cli -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'catchfree.cli'`

- [ ] **Step 3: Write `catchfree/cli.py`**

Move `catchfree.py:361-369`, `:484-490`, `:493-502` and `:584-654`, restructured onto the
backend. The connect command now renders events instead of printing inline:

```python
"""The command line. Same commands and same output as the original single file."""

import argparse
import json
import os
import signal
import ssl
import subprocess
import sys
import time
import xmlrpc.client

from .backend import DirectBackend, FakeBackend
from .dump import json_default
from .errors import Talk2MError
from .protocol import ACCOUNT_SERVER
from .vpn import ECATCHER_TAP, IS_WINDOWS, is_admin

DEFAULT_CREDENTIALS = os.path.join(os.path.expanduser("~"), ".catchfree.json")

STEP_GLYPH = {"start": "\u25cc", "ok": "\u2713", "fail": "\u2717"}


def load_credentials(path):
    """Read {"account","user","password"} from a JSON file.

    Keeps the password out of shell history, argv (visible to other processes
    via ps or Task Manager) and any terminal transcript. Restrict the file:
    chmod 600, or on Windows `icacls %USERPROFILE%\\.catchfree.json /inheritance:r
    /grant:r %USERNAME%:R`.
    """
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not IS_WINDOWS and (os.stat(path).st_mode & 0o077):
        print("warning: %s is readable by other users; chmod 600 it" % path, file=sys.stderr)
    return {key: data.get(key) for key in ("account", "user", "password")}


def resolve_credentials(args, stored):
    return tuple(getattr(args, field) or stored.get(field)
                 for field in ("account", "user", "password"))


def build_parser():
    parser = argparse.ArgumentParser(description="Talk2M VPN client (unofficial)")
    parser.add_argument("--credentials",
                        default=os.environ.get("CATCHFREE_CREDENTIALS", DEFAULT_CREDENTIALS),
                        help='JSON file with {"account","user","password"} (default %s)'
                             % DEFAULT_CREDENTIALS)
    parser.add_argument("--account", default=os.environ.get("CATCHFREE_ACCOUNT"))
    parser.add_argument("--user", default=os.environ.get("CATCHFREE_USER"))
    parser.add_argument("--password", default=os.environ.get("CATCHFREE_PASSWORD"))
    parser.add_argument("--sms-code", help="2FA code, if the account enforces two-step login")
    parser.add_argument("--send-sms", action="store_true",
                        help="ask Talk2M to text a 2FA code to the primary phone")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--server", default=os.environ.get("CATCHFREE_SERVER"),
                        help="account server (default %s)" % ACCOUNT_SERVER)
    parser.add_argument("--backend", choices=("auto", "direct", "fake"),
                        default=os.environ.get("CATCHFREE_BACKEND", "auto"),
                        help="auto is direct until the service lands (phase 2)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list the fleet").set_defaults(func=cmd_list)
    sub.add_parser("status", help="show the current connection").set_defaults(func=cmd_status)
    dump = sub.add_parser("dump", help="dump everything the API exposes as JSON")
    dump.add_argument("-o", "--output", help="write to a file instead of stdout")
    dump.add_argument("--full", action="store_true",
                      help="add per-device calls (vpn endpoints, applications, tunnel measure)")
    dump.add_argument("--include-config", action="store_true",
                      help="with --full, also retrieve each Ewon's configuration (slow)")
    dump.add_argument("--language", default="en", help="language for firmware descriptions")
    dump.set_defaults(func=cmd_dump)
    connect = sub.add_parser("connect", help="open the tunnel to one device")
    connect.add_argument("device", help="device name or id")
    connect.set_defaults(func=cmd_connect)
    return parser


def make_backend(name, server):
    if name == "fake":
        return FakeBackend()
    return DirectBackend(server)


# -- commands

def cmd_list(backend, _args):
    print("%-6s %-28s %-16s %-18s %s" % ("id", "name", "vpn ip", "lan", "status"))
    for row in backend.fleet():
        lan = "%s/%s" % (row.get("lanIp") or "-", row.get("subnetMask") or "-")
        print("%-6s %-28s %-16s %-18s %s"
              % (row["id"], row["name"], row.get("vpnIp") or "-", lan, row["status"]))


def cmd_status(backend, _args):
    status = backend.status()
    device = status.get("device")
    if not device:
        print("idle")
        return
    print("connected to %s via %s dev %s" % (device.get("name"), status.get("gateway"),
                                             status.get("ifname")))
    for net in status.get("routes") or []:
        print("  route %s" % net)


def cmd_dump(backend, args):
    out = backend.dump(full=args.full, include_config=args.include_config,
                       language=args.language)
    text = json.dumps(out, indent=2, sort_keys=False, default=json_default, ensure_ascii=False)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print("wrote %s (%.1f KB)" % (args.output, len(text) / 1024.0), file=sys.stderr)
    else:
        print(text)


def warn_if_adapter_busy():
    """On Windows there is one TAP adapter and eCatcher's service owns it while connected."""
    if not IS_WINDOWS:
        return
    out = subprocess.run(["tasklist", "/fi", "imagename eq openvpn.exe"],
                         capture_output=True, text=True).stdout.lower()
    if "openvpn.exe" in out:
        print("warning: openvpn.exe is already running (eCatcher connected?). The %s adapter can "
              "only\n         be held by one process -- disconnect eCatcher first, or expect an "
              "open_tun failure." % ECATCHER_TAP, file=sys.stderr)


def cmd_connect(backend, args):
    warn_if_adapter_busy()

    def render(event):
        if event.step == "log":
            if args.verbose:
                print("  openvpn| %s" % event.message, file=sys.stderr)
            return
        if event.status == "start":
            return
        print("%s %s" % (STEP_GLYPH.get(event.status, " "), event.message), file=sys.stderr)

    backend.subscribe(render)
    backend.connect(args.device)
    print("\nconnected. Ctrl-C to disconnect.", file=sys.stderr)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        while backend.status().get("state") == "connected":
            time.sleep(1)
    except KeyboardInterrupt:
        print("\ndisconnecting...", file=sys.stderr)
    finally:
        backend.disconnect()


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    stored = load_credentials(args.credentials)
    account, user, password = resolve_credentials(args, stored)
    if not (account and user and password):
        parser.error("no credentials: set CATCHFREE_ACCOUNT/_USER/_PASSWORD, or write %s\n"
                     '       {"account": "...", "user": "...", "password": "..."}'
                     % args.credentials)
    if args.cmd == "connect" and args.backend != "fake" and not is_admin():
        parser.error("connect needs %s (TAP device and routes)"
                     % ("an elevated shell (Run as Administrator)" if IS_WINDOWS else "root"))

    backend = make_backend(args.backend, args.server or ACCOUNT_SERVER)
    try:
        result = backend.login(account, user, password,
                               sms_code=args.sms_code, send_sms=args.send_sms)
        if result.status == "two_step_required":
            raise Talk2MError(describe_two_step(result.two_step, args.send_sms))
        # stderr, so `dump` can be piped as clean JSON
        print("logged in on account %s" % account, file=sys.stderr)
        args.func(backend, args)
    except (Talk2MError, ssl.SSLError, xmlrpc.client.ProtocolError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    finally:
        backend.logout()
    return 0


def describe_two_step(two_step, send_sms):
    detail = []
    if two_step.get("isWrongTwoStepAuthenticationCode"):
        detail.append("the code was wrong")
    if two_step.get("remainingAttemptCount") is not None:
        detail.append("%s attempts left" % two_step["remainingAttemptCount"])
    if two_step.get("primaryPhoneNumberTail"):
        detail.append("phone ending %s" % two_step["primaryPhoneNumberTail"])
    return ("this account requires two-step authentication%s.\n"
            "       Re-run with --send-sms to have a code sent, then --sms-code <code>.\n"
            "       For unattended use, create a Talk2M user without 2FA."
            % (" (%s)" % ", ".join(detail) if detail else ""))
```

- [ ] **Step 4: Add `catchfree/__main__.py`**

```python
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_cli -v`
Expected: PASS, 12 tests.

- [ ] **Step 6: Replace `catchfree.py` with the shim**

Overwrite the whole file:

```python
#!/usr/bin/env python3
"""Compatibility entry point. The client lives in the catchfree package now.

Kept because scripts and docs refer to ./catchfree.py; `python3 -m catchfree`
and the catchfree.pyz zipapp are the same program.
"""

import sys

from catchfree.cli import main

if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 7: Verify the whole suite and both entry points**

```bash
python3 -m unittest discover -s tests -t . -v
python3 -m py_compile catchfree.py
CATCHFREE_BACKEND=fake CATCHFREE_ACCOUNT=A CATCHFREE_USER=u CATCHFREE_PASSWORD=p ./catchfree.py list
CATCHFREE_BACKEND=fake CATCHFREE_ACCOUNT=A CATCHFREE_USER=u CATCHFREE_PASSWORD=p python3 -m catchfree list
```

Expected: every test passes; both `list` invocations print the same five-row fleet table.

- [ ] **Step 8: Live canary — run this yourself, with real credentials**

```bash
./catchfree.py list
```

Expected: the real fleet, in the same column layout as before the refactor. This is the check
`CLAUDE.md` names, and it is the only thing that proves the transport and login survived. **Do not
run `connect` against production as part of this task** — it disconnects whoever that Talk2M user
currently has connected. Phase 2 tests `connect` deliberately, once.

**Amendments from review.** Review found five regressions against the retired client, fixed in
`107bffc`. The shipped `catchfree/cli.py` is authoritative:

1. **A dropped tunnel exits 1 again.** The wait loop returned cleanly when the session tore itself
   down, so `main` returned 0. A `systemd Restart=on-failure`, an `until ... do` retry loop, or a
   `&&` chain would have read a dead production tunnel as success. `cmd_connect` now raises when the
   loop ends without a `KeyboardInterrupt`.
2. **Ctrl-C during the connect sequence no longer tracebacks.** `backend.connect()` sat outside the
   `try`, and `ConnectSession.connect` catches only `Exception`, so an interrupt during the endpoint,
   tunnel or registration steps — up to two minutes of polling — escaped uncaught. The original
   wrapped the whole sequence.
3. **`FakeBackend` resolves a device by name or id**, mirroring `Talk2M.find_device`. It matched
   integer ids only, so under `--backend fake` both `connect MACHINE-042` and `connect 1` failed —
   leaving `cmd_connect` with no end-to-end coverage at the very commit that retires the original.
4. **`list` prints `?` for an unmapped status**, as the original did. `fleet_rows` keeps the better
   name `unknown` for the data layer and the GUI; only the CLI's rendering is pinned.
5. **The login notice names the user again** (`logged in as user %s on account %s`). `LoginResult`
   gained a `user_id` field to carry it.

The header assertion was also tightened to compare the whole line, since splitting on whitespace made
`"vpn ip"` two tokens and pinned no column widths at all.

- [ ] **Step 9: Commit**

```bash
git add catchfree/cli.py catchfree/__main__.py catchfree.py tests/test_cli.py
git commit -m "Move the CLI onto the Backend interface and retire the old file

Same subcommands, flags, column layout and exit codes; catchfree.py is
now a shim so existing scripts and docs keep working. Adds --backend fake for
development and a status subcommand.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

### Task 10: Documentation and the rule change

**Files:**
- Modify: `CLAUDE.md`
- Modify: `README.md`
- Create: `tests/README.md`

**Interfaces:**
- Consumes: nothing. Produces: nothing. This task exists so the next session does not undo phase 1.

- [ ] **Step 1: Rewrite the Conventions section of `CLAUDE.md`**

Replace the bullet `- Keep it one file. It is a tool, not a package.` with:

```markdown
- One package, not one file. `catchfree/` holds the client; `catchfree.py` is a shim kept for
  existing scripts. The privileged process stays standard-library only and ships as readable
  source — no third-party code runs as root. Third-party dependencies are allowed only in the
  unprivileged GUI (`catchfree/gui/`). The CLI stays stdlib-only so it can ship as a single zipapp.
```

- [ ] **Step 2: Update the Layout table in `CLAUDE.md`**

Replace the `catchfree.py` row with rows for `catchfree/errors.py`, `protocol.py`, `vpn.py`,
`session.py`, `dump.py`, `backend.py`, `cli.py`, and a `catchfree.py` row reading
"compatibility shim; the CLI lives in `catchfree/cli.py`". Add a `docs/superpowers/specs/` row pointing
at the GUI design.

- [ ] **Step 3: Replace the Checks section of `CLAUDE.md`**

```markdown
## Checks

```bash
python3 -m unittest discover -s tests -t . -v   # the suite: stdlib only, no network, no root
python3 -m py_compile catchfree.py
./catchfree.py list                        # cheapest live end-to-end check; the canary
                                                # after HMS updates
```

The suite covers the pure logic — ovpn config, endpoint choice, openvpn log parsing, route conflict
planning, fault translation, the connect state machine, dump redaction. It never calls Talk2M. Live
calls are still the only proof the protocol matches, so run `list` after touching transport or login.

`CATCHFREE_BACKEND=fake` runs any command against canned data, with no account and no network.
```

- [ ] **Step 4: Update `README.md`**

In "How it works", change `catchfree.py` to `catchfree/` and note the shim. In "Usage", add:

```markdown
`python3 -m catchfree <command>` and `./catchfree.py <command>` are the same program.
Set `CATCHFREE_BACKEND=fake` to run against canned data — useful for trying the commands out
without an account.
```

- [ ] **Step 5: Write `tests/README.md`**

```markdown
# Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

Standard library only, no network, no root, no Talk2M account. Every test that would otherwise reach
the API, openvpn or the route table uses an injected fake — see `ConnectSession`'s `tunnel_starter`
and `route_applier` arguments, and `catchfree.backend.FakeBackend`.

What is deliberately not covered here, because only production can answer it: that the XML-RPC
transport, the login call and the fault codes still match what HMS serves. `./catchfree.py list`
is that check.
```

- [ ] **Step 6: Verify nothing regressed**

```bash
python3 -m unittest discover -s tests -t . -v
```

Expected: every test passes.

- [ ] **Step 7: Commit**

```bash
git add CLAUDE.md README.md tests/README.md
git commit -m "Update the working notes for the package layout

Replaces the one-file rule with the dependency boundary that replaces it:
stdlib only everywhere the privileged process runs, third-party code confined
to the GUI. Records how to run the suite and what it deliberately does not
cover.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>"
```

---

## Done when

- `python3 -m unittest discover -s tests -t . -v` passes in full on a box with no Talk2M account.
- `./catchfree.py list` prints the real fleet, unchanged in layout from before the refactor.
- `CATCHFREE_BACKEND=fake ./catchfree.py list` works with no network.
- `CLAUDE.md` describes the package, not the single file.
- Nothing in `catchfree/` outside `gui/` imports anything that is not standard library.

Phase 2 (`catchfree/daemon.py`, the socket protocol, `ServiceBackend`, service-aware `--backend auto`)
starts from here.

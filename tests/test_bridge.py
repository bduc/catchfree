"""catchfree/bridge.py: the one seam the web layer is allowed to call.

Runs against FakeBackend only -- no network, no root, no real account, no
browser. Every value that would leave this process is round-tripped through
json.dumps here, because that marshalling is the real contract: a NamedTuple,
a set, or an object with a __dict__ is a 500 out of the HTTP server (or, with
the webview this replaced, a silent crash in the window), not a Python
exception anywhere visible.
"""

import io
import json
import os
import queue
import re
import shutil
import stat
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest import mock

from catchfree import daemon, stats
from catchfree.backend import DirectBackend, FakeBackend
from catchfree.errors import Fault, Talk2MError
from catchfree import bridge as bridge_module
from catchfree.web.server import ASSETS
from catchfree.bridge import Bridge
from catchfree.service import ServiceBackend
from catchfree.session import STEPS, Event, State

DEVICE = "MACHINE-042"  # the one canned device this task is scoped to


def _wait_until(condition, timeout=2.0, interval=0.01):
    """Poll condition() until it is true or timeout elapses; bounded either way.

    Event delivery runs on Bridge's own pump thread (see bridge.py's _drain),
    so a test asserting on delivered events cannot just check right after the
    call that queued them -- but it must not block forever either if the fix
    is broken, hence the bound.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()


class ExplodingBackend(FakeBackend):
    """connect() always refuses, as if another session held the device."""

    def connect(self, device_id):
        raise Talk2MError("Another session is already connected as this user",
                          fault=Fault(605, "MaximumNumberOfConnectedUserReached",
                                      "too many", "Disconnect the other session", ""))


class CountingFleetBackend(FakeBackend):
    """Counts fleet() calls, to prove the login probe is cached, not repeated."""

    def __init__(self, *args, **kwargs):
        super(CountingFleetBackend, self).__init__(*args, **kwargs)
        self.fleet_calls = 0

    def fleet(self):
        self.fleet_calls += 1
        return super(CountingFleetBackend, self).fleet()


class FlakyFleetBackend(FakeBackend):
    """Counts fleet() calls like CountingFleetBackend, and can be told to
    fail on demand -- for the fleet-refresh-throttle tests that need to
    prove a failed refresh still backs off by the interval (not retried on
    every snapshot() while it keeps failing) and still leaves the previous
    fleet in place.
    """

    def __init__(self, *args, **kwargs):
        super(FlakyFleetBackend, self).__init__(*args, **kwargs)
        self.fleet_calls = 0
        self.fail_fleet = False

    def fleet(self):
        self.fleet_calls += 1
        if self.fail_fleet:
            raise Talk2MError("boom", fault=Fault(None, "InternalError", "boom", "", ""))
        return super(FlakyFleetBackend, self).fleet()


class BlockingFleetBackend(FakeBackend):
    """fleet() blocks until released, so a test can catch several concurrent
    snapshot() calls all mid-refresh at once and prove only one of them
    actually reached the backend.
    """

    def __init__(self, *args, **kwargs):
        super(BlockingFleetBackend, self).__init__(*args, **kwargs)
        self.fleet_calls = 0
        self.entered = threading.Event()
        self.release = threading.Event()

    def fleet(self):
        self.fleet_calls += 1
        self.entered.set()
        self.release.wait(2.0)
        return super(BlockingFleetBackend, self).fleet()


class UnavailableBackend(FakeBackend):
    """status() fails the way ServiceBackend does when catchfreed is not running."""

    def status(self):
        raise Talk2MError("the catchfree service is not running",
                          fault=Fault(None, "ServiceUnavailable",
                                      "the catchfree service is not running",
                                      "start it with systemctl", ""))


class BuggyBackend(FakeBackend):
    """Raises something that is not even a Talk2MError, simulating a bug."""

    def stats(self):
        raise RuntimeError("boom")

    def disconnect(self):
        raise RuntimeError("boom")


class LeakyBackend(FakeBackend):
    """A pathological backend that echoes the submitted password in its fault.

    Nothing real does this -- errors.FAULTS is all curated, static text, and
    FakeBackend/DirectBackend/ServiceBackend never interpolate a password into
    a message -- but the password crossing Bridge.login is the one place a
    future bug elsewhere would turn into a credential sitting in a browser's
    console, so the bridge is expected to defend against it anyway.
    """

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise Talk2MError("rejected password %r (code %s) for %s"
                          % (password, sms_code, user))


class ExplodingLoginBackend(FakeBackend):
    """login() always refuses with a curated InvalidCredentials fault --
    what a wrong password looks like for real (errors.FAULTS' own entry),
    without touching Talk2M.
    """

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise Talk2MError(
            "Incorrect account, user or password.",
            fault=Fault(1001, "InvalidCredentials",
                       "Incorrect account, user or password.",
                       "All three have to match.", ""))


class BuggyLoginBackend(FakeBackend):
    """Raises a bare Exception (a bug, not an expected refusal) that happens
    to echo the password -- the diagnostic path must redact it exactly like
    the expected-fault path already does.
    """

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise RuntimeError("unexpected failure with password %r" % password)


class RawPasswordLeakBackend(FakeBackend):
    """Raises a bare Exception whose message embeds the password verbatim --
    no %r from the backend itself -- so a leak test exercises _diagnostic's
    OWN formatting rather than a repr the backend already applied.

    Mirrors FINDING 1's exact reproduction: `RuntimeError("...password %s" %
    pw)`. `_diagnostic` used to build its line with `"%s: %r" % (where, exc)`,
    and %r calls repr() on the exception, which escapes backslashes, quotes
    and control characters in the message -- so a literal `str.replace` of
    the raw secret against that escaped text silently fails to match, and the
    escaped-but-still-readable password reaches stderr uncensored.
    """

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise RuntimeError("unexpected failure with password %s" % password)


class BlockingCallback(object):
    """A GUI callback that blocks on its first call, standing in for
    an event stream writing to a socket whose browser has gone away.

    Only the first call blocks: whichever thread reaches it first (the direct
    caller, pre-fix, or the dedicated pump thread, post-fix) is the one that
    matters for these tests, and later events piling up behind it would only
    add unbounded, uninteresting delay to a red (unfixed) run.
    """

    def __init__(self, block_seconds=1.5):
        self.entered = threading.Event()
        self._release = threading.Event()
        self._block_seconds = block_seconds
        self._blocked_once = False
        self.calls = []

    def __call__(self, event):
        self.calls.append(event)
        if self._blocked_once:
            return
        self._blocked_once = True
        self.entered.set()
        self._release.wait(self._block_seconds)

    def release(self):
        self._release.set()


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.bridge = Bridge(self.backend)

    # -- snapshot

    def test_snapshot_is_json_serialisable_in_every_state(self):
        # The bridge marshals through JSON; a datetime or an Event here
        # is a runtime crash in the window, not a test failure.
        json.dumps(self.bridge.snapshot())
        self.bridge.login("test-account", "test-user", "test-password")
        json.dumps(self.bridge.snapshot())
        self.bridge.connect(DEVICE)
        json.dumps(self.bridge.snapshot())

    def test_snapshot_before_login_reports_idle_and_an_empty_fleet(self):
        snap = self.bridge.snapshot()
        self.assertEqual(snap["state"], State.IDLE)
        self.assertEqual(snap["fleet"], [])
        self.assertEqual(snap["stats"], stats.idle_stats())
        self.assertIsNone(snap["account"])
        self.assertIsNone(snap["user"])
        self.assertFalse(snap["loggedIn"])
        self.assertEqual(snap["deviceCount"], 0)
        self.assertTrue(snap["serviceOk"])

    def test_snapshot_after_login_carries_the_fleet_and_the_account(self):
        self.bridge.login("test-account", "test-user", "test-password")
        snap = self.bridge.snapshot()
        self.assertEqual(snap["account"], "test-account")
        self.assertEqual(snap["user"], "test-user")
        self.assertTrue(snap["loggedIn"])
        self.assertEqual(snap["deviceCount"], len(snap["fleet"]))
        self.assertGreater(snap["deviceCount"], 0)

    # -- loggedIn: a session this Bridge discovered, not only one it started
    # (FINDING: the GUI bug this task fixes -- see docs/superpowers/specs's
    # 2026-09-04 GUI design, "Startup", and bridge.py's own snapshot()/
    # _probe_logged_in() comments)

    def test_snapshot_discovers_a_session_it_did_not_start(self):
        # The normal case: the daemon (here, the backend standing in for it)
        # already has a session going before this Bridge -- and the GUI
        # window it serves -- ever existed.
        backend = FakeBackend()
        backend.login("test-account", "test-user", "test-password")
        bridge = Bridge(backend)   # never told to log in itself
        snap = bridge.snapshot()
        self.assertTrue(snap["loggedIn"])
        self.assertGreater(snap["deviceCount"], 0)
        self.assertEqual(snap["fleet"], backend.fleet())
        # Genuinely unknown to THIS Bridge -- it never called login() itself,
        # and the daemon has no method that says who a session it did not
        # start belongs to. None, not a guess.
        self.assertIsNone(snap["account"])
        self.assertIsNone(snap["user"])

    def test_snapshot_reports_not_logged_in_for_a_fresh_backend(self):
        snap = self.bridge.snapshot()
        self.assertFalse(snap["loggedIn"])
        self.assertIsNone(snap["account"])
        self.assertIsNone(snap["user"])

    def test_the_login_probe_is_cached_not_repeated(self):
        # snapshot() runs on every render and every pushed event; the probe
        # must cost one fleet() call for the life of this Bridge, not one per
        # snapshot(). FakeBackend.login() already makes one fleet() call of
        # its own (building the LoginResult), before this Bridge even exists
        # -- so what matters is the DELTA the Bridge itself is responsible
        # for, not the raw count.
        backend = CountingFleetBackend()
        backend.login("test-account", "test-user", "test-password")
        before = backend.fleet_calls
        bridge = Bridge(backend)
        snap = None
        for _ in range(5):
            snap = bridge.snapshot()
        self.assertTrue(snap["loggedIn"])
        self.assertEqual(backend.fleet_calls - before, 1)

    def test_a_bridge_that_logs_in_itself_never_probes(self):
        # login() is itself the proof loggedIn is True; a Bridge that already
        # knows must not spend a second fleet() call confirming it. The one
        # call login() causes is FakeBackend.login()'s own (building the
        # LoginResult) -- what this test guards is that snapshot() afterwards
        # adds none of its own on top.
        backend = CountingFleetBackend()
        bridge = Bridge(backend)
        bridge.login("test-account", "test-user", "test-password")
        after_login = backend.fleet_calls
        bridge.snapshot()
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls, after_login)

    def test_a_probe_failure_never_raises_and_reports_not_logged_in(self):
        class BuggyFleetBackend(FakeBackend):
            def fleet(self):
                raise RuntimeError("boom")

        captured = io.StringIO()
        with redirect_stderr(captured):
            bridge = Bridge(BuggyFleetBackend())
            snap = bridge.snapshot()
        json.dumps(snap)
        self.assertFalse(snap["loggedIn"])
        self.assertIn("boom", captured.getvalue())

    def test_the_probe_does_not_run_or_cache_while_the_service_is_unreachable(self):
        bridge = Bridge(UnavailableBackend())
        snap = bridge.snapshot()
        self.assertFalse(snap["loggedIn"])
        self.assertFalse(snap["serviceOk"])
        # Not merely False but genuinely unprobed: UnavailableBackend's
        # status() always fails, so this proves a down service is never
        # latched into a permanent "not logged in" for the rest of this
        # Bridge's life -- see _probe_logged_in's own comment on why that
        # would be the wrong thing to cache.
        self.assertIsNone(bridge._logged_in)

    def test_snapshot_after_connect_reports_connected_state(self):
        self.bridge.login("test-account", "test-user", "test-password")
        self.bridge.connect(DEVICE)
        snap = self.bridge.snapshot()
        self.assertEqual(snap["state"], State.CONNECTED)
        self.assertEqual(snap["status"]["device"]["name"], DEVICE)

    def test_snapshot_keys_never_vary(self):
        before = set(self.bridge.snapshot())
        self.bridge.login("test-account", "test-user", "test-password")
        self.bridge.connect(DEVICE)
        self.assertEqual(set(self.bridge.snapshot()), before)

    def test_snapshot_reports_serviceOk_false_when_the_backend_is_unreachable(self):
        bridge = Bridge(UnavailableBackend())
        snap = bridge.snapshot()
        json.dumps(snap)
        self.assertFalse(snap["serviceOk"])
        self.assertEqual(snap["state"], State.IDLE)

    def test_snapshot_survives_a_backend_bug_in_stats(self):
        # stats() raising something other than Talk2MError must not escape
        # snapshot() either -- "no exception may escape a bridge method" does
        # not have a carve-out for bugs versus expected faults.
        # Stderr captured (FINDING 5): BuggyBackend.stats() is a bare bug, so
        # snapshot()'s own _diagnostic prints a "warning: bridge: ..." line --
        # real, expected noise, but it must not pollute the suite's output.
        captured = io.StringIO()
        with redirect_stderr(captured):
            bridge = Bridge(BuggyBackend())
            snap = bridge.snapshot()
        json.dumps(snap)
        self.assertEqual(snap["stats"], stats.idle_stats())
        self.assertIn("boom", captured.getvalue())

    # -- faults become envelopes, not exceptions

    def test_a_fault_becomes_an_envelope_not_an_exception(self):
        bridge = Bridge(ExplodingBackend())
        bridge.login("test-account", "test-user", "test-password")
        got = bridge.connect(DEVICE)
        json.dumps(got)
        self.assertFalse(got["ok"])
        self.assertIn("already connected", got["error"]["message"])
        self.assertTrue(got["error"]["hint"])
        self.assertEqual(got["error"]["code"], "MaximumNumberOfConnectedUserReached")

    def test_a_non_talk2m_exception_also_becomes_an_envelope(self):
        # Stderr captured (FINDING 5): disconnect()'s own _diagnostic prints a
        # "warning: bridge: ..." line for this bare bug -- expected, but kept
        # out of the suite's output.
        captured = io.StringIO()
        with redirect_stderr(captured):
            bridge = Bridge(BuggyBackend())
            got = bridge.disconnect()
        json.dumps(got)
        self.assertFalse(got["ok"])
        self.assertIn("boom", got["error"]["message"])
        self.assertIn("boom", captured.getvalue())

    # -- unexpected bugs are loud on stderr; expected faults are quiet

    def test_a_bug_prints_a_diagnostic_to_stderr(self):
        captured = io.StringIO()
        with redirect_stderr(captured):
            Bridge(BuggyBackend()).disconnect()
        self.assertIn("boom", captured.getvalue())

    def test_an_expected_fault_prints_nothing_to_stderr(self):
        # ExplodingBackend.connect raises a curated Talk2MError -- an expected
        # refusal path, not a bug -- so it must stay quiet. Printing here would
        # make every ordinary "someone else is connected" refusal look like a
        # crash on the console.
        captured = io.StringIO()
        with redirect_stderr(captured):
            bridge = Bridge(ExplodingBackend())
            bridge.login("test-account", "test-user", "test-password")
            bridge.connect(DEVICE)
        self.assertEqual(captured.getvalue(), "")

    def test_a_login_bug_diagnostic_is_still_redacted(self):
        # A bare Exception (a bug) must still be logged loudly, but the
        # password must never appear in what gets printed, exactly like the
        # returned envelope is already redacted.
        captured = io.StringIO()
        with redirect_stderr(captured):
            got = Bridge(BuggyLoginBackend()).login("test-account", "test-user", "hunter2")
        self.assertFalse(got["ok"])
        self.assertNotIn("hunter2", captured.getvalue())
        self.assertTrue(captured.getvalue())  # something was printed, just scrubbed

    def test_diagnostic_does_not_leak_awkward_password_characters(self):
        # FINDING 1: _diagnostic used to build its stderr line with
        # "%s: %r" % (where, exc). %r calls repr() on the exception, which
        # escapes backslashes, newlines and quotes in its message BEFORE the
        # literal str.replace redaction runs -- so a password containing any
        # of those characters no longer matches the literal being replaced,
        # and reaches stderr in escaped-but-perfectly-readable form. On this
        # project stderr goes to the systemd journal, so this is a real
        # credential leak, not a cosmetic one.
        #
        # Each password below isolates one of the awkward character classes
        # the finding names: a backslash, a newline, and a single quote
        # together with a double quote (one password covers both quote
        # marks, since %r's escaping of one is the same bug as the other).
        awkward_passwords = [
            "p\\ss",       # backslash
            "line\nbreak",  # newline
            "a'b\"c",      # single quote and double quote
        ]
        for pw in awkward_passwords:
            with self.subTest(pw=pw):
                captured = io.StringIO()
                with redirect_stderr(captured):
                    got = Bridge(RawPasswordLeakBackend()).login(
                        "test-account", "test-user", pw)
                stderr_text = captured.getvalue()
                self.assertFalse(got["ok"])
                # Neither the raw password nor its repr()-escaped form (what
                # the old "%r" implementation let through) may appear.
                self.assertNotIn(pw, stderr_text)
                self.assertNotIn(repr(pw), stderr_text)
                self.assertIn("[redacted]", stderr_text)
                # And the envelope returned over the wire must stay clean
                # too -- this test is about the stderr path specifically,
                # but the invariant is absolute everywhere.
                self.assertNotIn(pw, json.dumps(got))

    def test_close_never_raises_even_when_release_refuses(self):
        class RefusingBackend(FakeBackend):
            def release(self):
                raise Talk2MError("nope")

        Bridge(RefusingBackend()).close()  # must not raise

    def test_close_never_raises_on_a_bare_bug_either(self):
        class BuggyRelease(FakeBackend):
            def release(self):
                raise RuntimeError("boom")

        # Stderr captured (FINDING 5): close()'s own _diagnostic prints a
        # "warning: bridge: ..." line for this bare bug -- expected, but kept
        # out of the suite's output.
        captured = io.StringIO()
        with redirect_stderr(captured):
            Bridge(BuggyRelease()).close()  # must not raise
        self.assertIn("boom", captured.getvalue())

    # -- close() is safe from any thread, and idempotent (FINDING 2)

    def test_close_called_from_inside_its_own_on_event_callback_does_not_raise(self):
        # Reproduces FINDING 2(a): a GUI event handler that reacts to an
        # event by tearing its own window down calls Bridge.close() from
        # INSIDE on_event -- i.e. from the pump thread itself. The old
        # _stop_pump() called self._pump.join() unconditionally, and a thread
        # cannot join itself: threading raises RuntimeError('cannot join
        # current thread'). _drain's own try/except around the on_event call
        # swallows that as a diagnostic instead of letting it surface here,
        # which is exactly the bug: close()'s remaining teardown (setting
        # self._pump back to None) never runs, and the exception is hidden
        # rather than visible.
        holder = {}

        def callback(event):
            # STEPS has no "connect" step (it's endpoint/tunnel/registered/
            # device/route) -- the last "ok" in the sequence is the one that
            # means the tunnel is up, which is the moment a real GUI handler
            # would plausibly react by closing its window.
            if event["step"] == STEPS[-1] and event["status"] == "ok":
                holder["bridge"].close()

        captured = io.StringIO()
        with redirect_stderr(captured):
            bridge = Bridge(FakeBackend(), on_event=callback)
            holder["bridge"] = bridge
            bridge.login("test-account", "test-user", "test-password")
            bridge.connect(DEVICE)
            # Teardown happens asynchronously on the pump thread; bounded
            # wait rather than a fixed sleep.
            self.assertTrue(_wait_until(lambda: bridge._pump is None),
                            "close() from inside on_event never finished tearing down")
        # A close() that raised internally would have shown up here as a
        # "warning: bridge: event callback: ..." diagnostic from _drain's
        # except clause -- proving close() itself never raised.
        self.assertNotIn("warning: bridge:", captured.getvalue())

    def test_concurrent_close_calls_never_raise(self):
        # Reproduces FINDING 2(b): two threads calling close() at the same
        # time both read self._pump for the None-check and then again for
        # .join() with no synchronisation, so the loser can find self._pump
        # already set to None by the winner and raise
        # AttributeError: 'NoneType' object has no attribute 'join'.
        release_calls = []
        backend = FakeBackend()
        backend.release = lambda: release_calls.append(1)
        bridge = Bridge(backend, on_event=lambda event: None)

        errors = []
        barrier = threading.Barrier(2)

        def call_close():
            barrier.wait(timeout=2)
            try:
                bridge.close()
            except Exception as exc:  # pragma: no cover - the bug this guards
                errors.append(exc)

        threads = [threading.Thread(target=call_close) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)

        self.assertFalse(any(t.is_alive() for t in threads), "a close() call hung")
        self.assertEqual(errors, [])
        self.assertIsNone(bridge._pump)
        # Idempotent: only the first close() should actually release.
        self.assertEqual(len(release_calls), 1)

    def test_close_before_any_event_is_delivered_still_stops_the_pump(self):
        bridge = Bridge(FakeBackend(), on_event=lambda event: None)
        bridge.close()
        self.assertIsNone(bridge._pump)

    def test_double_close_is_a_safe_no_op(self):
        release_calls = []
        backend = FakeBackend()
        backend.release = lambda: release_calls.append(1)
        bridge = Bridge(backend, on_event=lambda event: None)
        bridge.close()
        bridge.close()  # must not raise
        self.assertIsNone(bridge._pump)
        self.assertEqual(len(release_calls), 1)

    def test_close_does_not_wait_out_the_full_join_timeout_when_the_stop_sentinel_is_lost(self):
        # FINDING 3: if a producer wins the queue slot _stop_pump frees for
        # the sentinel, put_nowait(_STOP) hits Full and the sentinel is
        # dropped silently. Shutdown must not depend solely on the sentinel
        # surviving the queue -- forced here by making every attempt to
        # enqueue _STOP fail, simulating "always loses the race."
        bridge = Bridge(FakeBackend(), on_event=lambda event: None)
        real_put_nowait = bridge._queue.put_nowait

        def put_nowait_that_always_drops_stop(item):
            if item is bridge_module._STOP:
                raise queue.Full()
            real_put_nowait(item)

        bridge._queue.put_nowait = put_nowait_that_always_drops_stop

        started = time.monotonic()
        bridge.close()
        elapsed = time.monotonic() - started

        # Well under _PUMP_JOIN_TIMEOUT: proves shutdown did not fall back to
        # burning the full join timeout with the pump still alive.
        self.assertLess(elapsed, bridge_module._PUMP_JOIN_TIMEOUT / 2)
        self.assertIsNone(bridge._pump)

    # -- _push is inert once closed (FINDING 4)

    def test_push_is_a_no_op_after_close(self):
        # There is no unsubscribe API (deliberately out of scope), so the
        # backend still holds a reference to _push after close(). A post-close
        # emit must cost nothing and retain nothing rather than silently
        # filling a queue nobody is left to drain.
        bridge = Bridge(FakeBackend(), on_event=lambda event: None)
        bridge.close()
        bridge._push(Event("log", "ok", "late event", ""))
        self.assertTrue(bridge._queue.empty())

    # -- credentials never leak

    def test_bad_credentials_do_not_appear_in_the_error(self):
        bridge = Bridge(FakeBackend())
        got = bridge.login("test-account", "test-user", "wrong-password")
        self.assertNotIn("wrong-password", json.dumps(got))

    def test_a_backend_that_echoes_the_password_is_still_redacted(self):
        got = Bridge(LeakyBackend()).login("test-account", "test-user", "hunter2",
                                            sms_code="123456")
        text = json.dumps(got)
        self.assertFalse(got["ok"])
        self.assertNotIn("hunter2", text)
        self.assertNotIn("123456", text)

    # -- every ok:False response carries an "error" key, no exceptions

    def test_two_step_response_has_an_error_key(self):
        # A front-end doing `if (!result.ok) showError(result.error)` must
        # never dereference an absent key -- this branch used to return
        # {"ok": False, "twoStep": {...}} with no "error" at all, which reads
        # undefined.message exactly at the 2FA prompt.
        bridge = Bridge(FakeBackend(fail_at="login"))
        got = bridge.login("test-account", "test-user", "test-password")
        self.assertFalse(got["ok"])
        self.assertIn("twoStep", got)
        self.assertIn("error", got)
        self.assertIsNone(got["error"])
        json.dumps(got)

    def test_every_ok_false_response_has_an_error_key(self):
        # Stderr captured (FINDING 5): BuggyBackend.disconnect() is a bare
        # bug, so its _diagnostic prints a "warning: bridge: ..." line --
        # expected, but kept out of the suite's output.
        captured = io.StringIO()
        with redirect_stderr(captured):
            responses = [
                Bridge(FakeBackend(fail_at="login")).login(
                    "test-account", "test-user", "test-password"),
                Bridge(LeakyBackend()).login("test-account", "test-user", "hunter2"),
                Bridge(BuggyBackend()).disconnect(),
            ]
            exploding = Bridge(ExplodingBackend())
            exploding.login("test-account", "test-user", "test-password")
            responses.append(exploding.connect(DEVICE))
        for got in responses:
            self.assertFalse(got["ok"])
            self.assertIn("error", got, "missing 'error' key in %r" % (got,))
        self.assertIn("boom", captured.getvalue())

    # -- the connect checklist step list, straight from session.STEPS

    def test_steps_matches_session_steps_exactly_in_order(self):
        # A front-end rendering a staged checklist must derive its step list
        # from here, not from a hand-copied literal in JS that silently
        # drifts the next time session.STEPS changes.
        self.assertEqual(tuple(self.bridge.steps()), STEPS)
        json.dumps(self.bridge.steps())

    # -- events: the real Event shape, not the brief's invented one

    def test_events_reach_the_callback_as_plain_dicts_with_the_real_fields(self):
        seen = []
        bridge = Bridge(FakeBackend(), on_event=seen.append)
        self.addCleanup(bridge.close)
        bridge.login("test-account", "test-user", "test-password")
        bridge.connect(DEVICE)
        # Delivery now runs on Bridge's own pump thread (see _drain), so
        # connect() returning only guarantees every event reached the queue,
        # not that on_event has been called for each of them yet. Wait for
        # the pump to catch up -- bounded, not a fixed sleep -- rather than
        # assume the old synchronous-delivery timing.
        expected = len(STEPS) * 2  # a "start" and an "ok" per step
        self.assertTrue(_wait_until(lambda: len(seen) >= expected),
                        "events were not delivered in time: %r" % (seen,))
        self.assertTrue(seen)
        for event in seen:
            json.dumps(event)
            self.assertEqual(set(event), {"step", "status", "message", "detail"})
            self.assertIn(event["step"], STEPS + ("log",))
            self.assertIn(event["status"], ("start", "ok", "fail"))
        self.assertEqual([e["step"] for e in seen if e["status"] == "ok"], list(STEPS))

    def test_a_raising_on_event_callback_does_not_break_the_connect_sequence(self):
        # DirectBackend runs this callback on Bridge's own pump thread now
        # (previously the thread draining openvpn's stdout directly); a
        # callback that raises or blocks must never take that thread down, or
        # the tunnel's event pump freezes with it.
        #
        # Stderr captured (FINDING 5): this callback raises on every single
        # event, so _drain's own diagnostic fires once per event -- real,
        # expected noise that must not pollute the suite's output. Bounded
        # wait (not a fixed sleep) for every diagnostic to land before
        # asserting on the captured text, since delivery runs on the pump
        # thread asynchronously from connect() returning.
        def exploding_callback(event):
            raise RuntimeError("the GUI's JS bridge blew up")

        captured = io.StringIO()
        with redirect_stderr(captured):
            bridge = Bridge(FakeBackend(), on_event=exploding_callback)
            self.addCleanup(bridge.close)
            bridge.login("test-account", "test-user", "test-password")
            got = bridge.connect(DEVICE)
            expected = len(STEPS) * 2  # a "start" and an "ok" per step
            self.assertTrue(
                _wait_until(lambda: captured.getvalue().count("event callback") >= expected),
                "not every event callback failure was diagnosed: %r" % captured.getvalue())
        self.assertTrue(got["ok"])
        self.assertEqual(got["result"]["state"], State.CONNECTED)
        self.assertIn("the GUI's JS bridge blew up", captured.getvalue())

    def test_a_blocking_on_event_callback_does_not_block_the_caller(self):
        # DirectBackend calls _push synchronously from whichever thread is
        # draining openvpn's stdout (or the thread inside connect() itself).
        # A callback that blocks -- on_event writes to a client's event
        # stream, and a socket can block -- must never delay that thread, or
        # the tunnel's own event pump freezes with it. _push must hand the
        # event to a queue and return immediately; a dedicated pump thread is
        # the only thing allowed to wait on the callback.
        callback = BlockingCallback(block_seconds=1.5)
        self.addCleanup(callback.release)
        bridge = Bridge(FakeBackend(), on_event=callback)
        self.addCleanup(bridge.close)

        started = time.monotonic()
        bridge.login("test-account", "test-user", "test-password")
        got = bridge.connect(DEVICE)
        elapsed = time.monotonic() - started

        self.assertTrue(got["ok"])
        self.assertEqual(got["result"]["state"], State.CONNECTED)
        # The callback blocks for 1.5s on its first call; a margin well under
        # that proves connect() did not wait on it.
        self.assertLess(elapsed, 1.0)
        # The callback did get invoked eventually, on its own thread.
        self.assertTrue(callback.entered.wait(5))

    def test_close_does_not_hang_when_the_pump_is_wedged(self):
        # Blocks far longer than close()'s own bounded join, so a passing
        # test proves the join actually has a bound rather than getting lucky
        # because the callback happened to finish on its own in time.
        callback = BlockingCallback(block_seconds=5.0)
        self.addCleanup(callback.release)
        bridge = Bridge(FakeBackend(), on_event=callback)
        bridge.login("test-account", "test-user", "test-password")
        bridge.connect(DEVICE)
        # Make sure the pump thread is actually inside the blocking callback
        # before timing close(), so this proves close() is bounded despite a
        # wedged callback rather than getting lucky on timing.
        self.assertTrue(callback.entered.wait(5))

        started = time.monotonic()
        bridge.close()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 3.0)

    # -- logs: same corrected shape, oldest first

    def test_logs_are_plain_dicts_oldest_first_with_the_real_fields(self):
        self.bridge.login("test-account", "test-user", "test-password")
        self.bridge.connect(DEVICE)
        rows = self.bridge.logs()["rows"]
        self.assertTrue(rows)
        json.dumps(rows)
        self.assertEqual(set(rows[0]), {"step", "status", "message", "detail"})
        self.assertEqual([r["step"] for r in rows if r["status"] == "ok"], list(STEPS))

    def test_logs_limit_is_passed_through(self):
        self.bridge.login("test-account", "test-user", "test-password")
        self.bridge.connect(DEVICE)
        rows = self.bridge.logs(limit=1)["rows"]
        self.assertEqual(len(rows), 1)

    # -- close releases, it does not log out

    def test_close_releases_rather_than_logging_out(self):
        calls = []
        backend = FakeBackend()
        backend.release = lambda: calls.append("release")
        backend.logout = lambda: calls.append("logout")
        Bridge(backend).close()
        self.assertEqual(calls, ["release"])


class FleetRefreshThrottleTests(unittest.TestCase):
    """snapshot() must keep the fleet current in a long-lived front end --
    the bug this task fixes: self._fleet was only ever set by login() and
    the login-discovery probe (_probe_logged_in), so every fleet row stayed
    frozen at whatever it was the moment a window logged in, however long
    that window then stayed open.

    The fix is a THROTTLE, not a refresh on every call: snapshot() is polled
    once a second by the desktop window and called on every pushed event by
    the browser's own event stream (a burst of them during a connect), and
    behind a ServiceBackend, fleet() is a full socket round trip carrying up
    to ~280 device rows -- not the trivial cost of status()/stats(). These
    tests use Bridge's injectable `clock` (matching DirectBackend's own
    `clock` parameter and CONNECTION_INFO_TTL tests in
    test_direct_backend.py, which this suite is deliberately styled after)
    to move time deterministically instead of sleeping real seconds.
    """

    def _bridge(self, backend=None, now=None):
        now = now if now is not None else [1000.0]
        backend = backend if backend is not None else CountingFleetBackend()
        bridge = Bridge(backend, clock=lambda: now[0])
        bridge.login("test-account", "test-user", "test-password")
        return bridge, backend, now

    def test_two_snapshots_inside_the_interval_cost_exactly_one_fleet_call(self):
        # From a completely fresh backend: login() itself makes the one
        # fleet() call that builds its own LoginResult (see FakeBackend.login)
        # and that answer already primes the throttle (bridge.py's
        # login()/_store_fleet) -- so two snapshot() calls taken right after,
        # both inside the interval, must not add a second or third fleet()
        # call re-confirming what login() just established. ONE fleet() call
        # for "log in, then poll twice" is exactly what this guards.
        now = [1000.0]
        backend = CountingFleetBackend()
        bridge = Bridge(backend, clock=lambda: now[0])
        bridge.login("test-account", "test-user", "test-password")
        bridge.snapshot()
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls, 1,
                         "two snapshots inside the interval must cost exactly one fleet() call")

    def test_a_further_snapshot_still_inside_the_interval_adds_no_call(self):
        # Same guarantee as above, phrased as a delta against a Bridge that
        # has already settled (so the assertion isolates snapshot()'s own
        # behaviour from login()'s one unavoidable fleet() call).
        bridge, backend, _now = self._bridge()
        before = backend.fleet_calls
        bridge.snapshot()
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls - before, 0,
                         "a snapshot inside the interval must not refetch the fleet")

    def test_a_snapshot_after_the_interval_elapses_refetches(self):
        bridge, backend, now = self._bridge()
        before = backend.fleet_calls
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls - before, 0)
        now[0] += bridge_module._FLEET_REFRESH_INTERVAL + 0.5
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls - before, 1,
                         "did not refetch once the throttle interval elapsed")

    def test_a_second_snapshot_still_within_a_longer_wait_does_not_refetch_twice(self):
        bridge, backend, now = self._bridge()
        before = backend.fleet_calls
        now[0] += bridge_module._FLEET_REFRESH_INTERVAL - 0.5
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls - before, 0,
                         "refetched before the throttle interval elapsed")

    def test_connect_invalidates_the_throttle_so_the_next_snapshot_refreshes_immediately(self):
        bridge, backend, now = self._bridge()
        bridge.snapshot()
        before = backend.fleet_calls
        bridge.connect(DEVICE)
        self.assertEqual(backend.fleet_calls, before,
                         "connect() itself must not call fleet()")
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls - before, 1,
                         "the very next snapshot after connect() must refresh, not wait "
                         "out the throttle interval")

    def test_disconnect_invalidates_the_throttle_so_the_next_snapshot_refreshes_immediately(self):
        bridge, backend, now = self._bridge()
        bridge.connect(DEVICE)
        bridge.snapshot()
        before = backend.fleet_calls
        bridge.disconnect()
        self.assertEqual(backend.fleet_calls, before,
                         "disconnect() itself must not call fleet()")
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls - before, 1,
                         "the very next snapshot after disconnect() must refresh, not "
                         "wait out the throttle interval")

    def test_a_failing_refresh_leaves_the_previous_fleet_in_place(self):
        backend = FlakyFleetBackend()
        now = [1000.0]
        bridge = Bridge(backend, clock=lambda: now[0])
        bridge.login("test-account", "test-user", "test-password")
        good_snapshot = bridge.snapshot()
        good_fleet = good_snapshot["fleet"]
        self.assertTrue(good_fleet)

        backend.fail_fleet = True
        now[0] += bridge_module._FLEET_REFRESH_INTERVAL + 0.5
        snap = bridge.snapshot()

        # A caller cannot tell "just refreshed" from "refresh failed" --
        # both look like a complete snapshot with the last known-good fleet.
        self.assertEqual(snap["fleet"], good_fleet)
        self.assertEqual(set(snap), set(good_snapshot))
        json.dumps(snap)   # still fully serialisable, nothing half-written

    def test_a_failing_refresh_still_backs_off_by_the_interval(self):
        # Mirrors DirectBackend._refresh_connections' own contract (see
        # test_direct_backend.py's test_a_faulting_refresh_still_backs_off_by_the_ttl):
        # a role-gated or flaky refresh must not be retried on every single
        # snapshot() while it keeps failing.
        backend = FlakyFleetBackend()
        now = [1000.0]
        bridge = Bridge(backend, clock=lambda: now[0])
        bridge.login("test-account", "test-user", "test-password")
        backend.fail_fleet = True
        now[0] += bridge_module._FLEET_REFRESH_INTERVAL + 0.5
        before = backend.fleet_calls
        bridge.snapshot()
        bridge.snapshot()
        self.assertEqual(backend.fleet_calls - before, 1,
                         "a failing refresh must not be retried on every snapshot() either")

    def test_a_failing_refresh_never_raises_out_of_snapshot(self):
        backend = FlakyFleetBackend()
        backend.login("test-account", "test-user", "test-password")
        backend.fail_fleet = True
        bridge = Bridge(backend, clock=lambda: 2000.0)
        snap = bridge.snapshot()   # must not raise
        json.dumps(snap)

    def test_concurrent_snapshots_do_not_produce_a_torn_or_duplicated_refresh(self):
        backend = BlockingFleetBackend()
        # FakeBackend.login() itself calls fleet() to build its own
        # LoginResult (see backend.py) -- pre-release the gate so THAT call
        # goes straight through instead of blocking this test before the
        # concurrent burst under test even starts.
        backend.release.set()
        bridge = Bridge(backend)
        bridge.login("test-account", "test-user", "test-password")
        before = backend.fleet_calls
        # Re-arm the gate for the burst below, and force the throttle to
        # look expired regardless of how much (real) time login() itself
        # took, so the burst is guaranteed to be the refresh under test.
        backend.release.clear()
        backend.entered.clear()
        bridge._fleet_refreshed_at = None

        results = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(6)

        def call():
            barrier.wait(timeout=2)
            snap = bridge.snapshot()
            with results_lock:
                results.append(snap)

        threads = [threading.Thread(target=call) for _ in range(6)]
        for t in threads:
            t.start()

        self.assertTrue(backend.entered.wait(2), "no thread ever reached fleet()")
        # The one thread that won the throttle is now blocked inside
        # backend.fleet(), holding no Bridge lock -- every OTHER concurrent
        # snapshot() call must find the throttle already stamped and return
        # on its own, not sit here waiting on the slow backend call too.
        for t in threads:
            t.join(1)
        still_running = [t for t in threads if t.is_alive()]
        self.assertEqual(len(still_running), 1,
                         "a concurrent snapshot() blocked behind another one's fleet() call")

        backend.release.set()
        still_running[0].join(2)
        self.assertFalse(still_running[0].is_alive(), "the winning refresh never finished")

        self.assertEqual(backend.fleet_calls - before, 1,
                         "several concurrent snapshot() calls must cost at most one fleet() call")
        self.assertEqual(len(results), 6)
        for result in results:
            json.dumps(result)
            self.assertTrue(result["fleet"])


class ExpiringFleetBackend(CountingFleetBackend):
    """fleet() answers with whatever fault `expire_with` holds, once set.

    Talk2M's own expiry (1051 InvalidToken) arrives on a call that otherwise
    works -- the backend still holds a session object, so FakeBackend's own
    logout() is the wrong model for it.
    """

    def __init__(self, *args, **kwargs):
        super(ExpiringFleetBackend, self).__init__(*args, **kwargs)
        self.expire_with = None

    def fleet(self):
        if self.expire_with is not None:
            self.fleet_calls += 1
            raise Talk2MError(self.expire_with.message, fault=self.expire_with)
        return super(ExpiringFleetBackend, self).fleet()


class SessionLossTests(unittest.TestCase):
    """A session that dies under a running Bridge must stop reading "logged in".

    The bug: _logged_in was set True by login() (or the first probe) and never
    cleared, so when the daemon restarted, reaped the session, or Talk2M
    expired the token, snapshot() went on saying loggedIn: True over a frozen
    fleet while every action failed with "not logged in" -- the web UI never
    showed its login screen again, and the tray had nothing to react to.
    """

    def _bridge(self, backend=None):
        now = [1000.0]
        backend = backend if backend is not None else ExpiringFleetBackend()
        bridge = Bridge(backend, clock=lambda: now[0])
        bridge.login("test-account", "test-user", "test-password")
        return bridge, backend, now

    def test_a_session_the_backend_dropped_reads_logged_out_once_the_fleet_refreshes(self):
        bridge, backend, now = self._bridge()
        backend.logout()
        now[0] += bridge_module._FLEET_REFRESH_INTERVAL + 1
        self.assertFalse(bridge.snapshot()["loggedIn"])

    def test_an_action_refused_for_no_session_reads_logged_out_at_once(self):
        bridge, backend, _now = self._bridge()
        backend.logout()
        result = bridge.connect(DEVICE)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "NotLoggedIn")
        self.assertFalse(bridge.snapshot()["loggedIn"])

    def test_talk2m_expiring_the_token_reads_logged_out(self):
        for name in ("InvalidToken", "SessionExpired"):
            with self.subTest(name=name):
                bridge, backend, now = self._bridge()
                backend.expire_with = Fault(1051, name, "expired", "", "")
                now[0] += bridge_module._FLEET_REFRESH_INTERVAL + 1
                self.assertFalse(bridge.snapshot()["loggedIn"])

    def test_any_other_refusal_leaves_the_session_alone(self):
        bridge, _backend, _now = self._bridge(ExplodingBackend())
        self.assertFalse(bridge.connect(DEVICE)["ok"])
        self.assertTrue(bridge.snapshot()["loggedIn"])

    def test_a_session_regained_elsewhere_is_noticed_without_hammering(self):
        # Logged out here, then logged back in by someone else on the same
        # daemon -- the web UI's own login screen, or `catchfree list`. The
        # Bridge has to find that out by itself, but at the fleet refresh's
        # own pace, never once per snapshot().
        bridge, backend, now = self._bridge()
        backend.logout()
        bridge.connect(DEVICE)
        backend.login("test-account", "test-user", "test-password")
        calls = backend.fleet_calls
        for _ in range(5):
            self.assertFalse(bridge.snapshot()["loggedIn"])
        self.assertEqual(backend.fleet_calls, calls)
        now[0] += bridge_module._FLEET_REFRESH_INTERVAL + 1
        self.assertTrue(bridge.snapshot()["loggedIn"])
        self.assertEqual(backend.fleet_calls, calls + 1)

    def test_logging_in_again_restores_it(self):
        bridge, backend, _now = self._bridge()
        backend.logout()
        bridge.connect(DEVICE)
        self.assertTrue(bridge.login("test-account", "test-user", "test-password")["ok"])
        self.assertTrue(bridge.snapshot()["loggedIn"])


class StartupLoginTests(unittest.TestCase):
    """default_account/default_user and startup_login(): the auto-login this
    task adds, so a GUI backed by ~/.catchfree.json (or CATCHFREE_ACCOUNT/
    _USER/_PASSWORD) opens straight onto the fleet instead of an interactive
    login screen -- see cli.py's cmd_web and web/server.py's run(), which is
    the only real caller of startup_login(). The end-to-end version of this
    -- a real server, a real HTTP sweep, grepping every response for a
    planted password -- lives in tests/test_web_server.py's AutoLoginTests;
    this file is the Bridge's own contract in isolation.
    """

    def test_default_account_and_user_are_exposed_before_any_login(self):
        bridge = Bridge(FakeBackend(), default_account="Acme", default_user="bob")
        snap = bridge.snapshot()
        json.dumps(snap)
        self.assertEqual(snap["defaultAccount"], "Acme")
        self.assertEqual(snap["defaultUser"], "bob")
        self.assertFalse(snap["loggedIn"])
        self.assertIsNone(snap["loginError"])
        self.assertIsNone(snap["twoStep"])

    def test_there_is_no_default_password_constructor_argument(self):
        # The hard constraint, checked at runtime rather than only at the
        # wire: __init__ must not even accept a password default to hold
        # onto, so a future edit cannot wire one up to snapshot() by
        # accident. TypeError, not a silent ignore -- Bridge.__init__ takes
        # no **kwargs, so an unknown keyword is already a hard failure.
        with self.assertRaises(TypeError):
            Bridge(FakeBackend(), default_password="hunter2")
        bridge = Bridge(FakeBackend(), default_account="Acme", default_user="bob")
        self.assertFalse(hasattr(bridge, "_default_password"))
        self.assertFalse(hasattr(bridge, "default_password"))
        self.assertNotIn("defaultPassword", bridge.snapshot())

    def test_a_missing_default_account_or_user_reports_none_not_empty_string(self):
        snap = Bridge(FakeBackend()).snapshot()
        self.assertIsNone(snap["defaultAccount"])
        self.assertIsNone(snap["defaultUser"])

    def test_startup_login_success_behaves_exactly_like_login(self):
        bridge = Bridge(FakeBackend(), default_account="Acme", default_user="bob")
        result = bridge.startup_login("Acme", "bob", "hunter2")
        self.assertTrue(result["ok"])
        snap = bridge.snapshot()
        json.dumps(snap)
        self.assertTrue(snap["loggedIn"])
        self.assertEqual(snap["account"], "Acme")
        self.assertEqual(snap["user"], "bob")
        self.assertIsNone(snap["loginError"])
        self.assertIsNone(snap["twoStep"])
        # The defaults survive a successful login too -- harmless, since the
        # login screen they would pre-fill is never shown again once
        # loggedIn is true, but they must not be cleared as a side effect.
        self.assertEqual(snap["defaultAccount"], "Acme")
        self.assertEqual(snap["defaultUser"], "bob")

    def test_startup_login_failure_is_recorded_for_snapshot_and_never_raises(self):
        bridge = Bridge(ExplodingLoginBackend(), default_account="Acme", default_user="bob")
        result = bridge.startup_login("Acme", "bob", "wrong-password")
        self.assertFalse(result["ok"])
        snap = bridge.snapshot()
        json.dumps(snap)
        self.assertFalse(snap["loggedIn"])
        self.assertIsNone(snap["account"])
        self.assertIsNone(snap["user"])
        self.assertIsNotNone(snap["loginError"])
        self.assertEqual(snap["loginError"]["code"], "InvalidCredentials")
        self.assertIsNone(snap["twoStep"])
        self.assertEqual(snap["defaultAccount"], "Acme")
        self.assertEqual(snap["defaultUser"], "bob")

    def test_startup_login_two_step_required_is_recorded_as_twoStep_not_loginError(self):
        backend = FakeBackend(fail_at="login")
        bridge = Bridge(backend, default_account="Acme", default_user="bob")
        result = bridge.startup_login("Acme", "bob", "hunter2")
        self.assertFalse(result["ok"])
        self.assertIsNotNone(result["twoStep"])
        snap = bridge.snapshot()
        json.dumps(snap)
        self.assertFalse(snap["loggedIn"])
        self.assertIsNone(snap["loginError"])
        self.assertEqual(snap["twoStep"]["primaryPhoneNumberTail"], "42")

    def test_startup_login_never_leaves_the_password_anywhere_in_the_snapshot(self):
        password = "distinctive-startup-password-7c3a"
        for backend in (FakeBackend(), ExplodingLoginBackend(), FakeBackend(fail_at="login")):
            bridge = Bridge(backend, default_account="Acme", default_user="bob")
            bridge.startup_login("Acme", "bob", password)
            blob = json.dumps(bridge.snapshot())
            self.assertNotIn(password, blob, type(backend).__name__)

    def test_startup_login_diagnostic_redacts_the_password_like_login_does(self):
        captured = io.StringIO()
        with redirect_stderr(captured):
            bridge = Bridge(BuggyLoginBackend())
            bridge.startup_login("test-account", "test-user", "hunter2")
        self.assertNotIn("hunter2", captured.getvalue())


DEFAULT_SETTINGS = {
    "openvpnPath": "",
    "protocol": "auto",
    "apiHost": "",
    "clientRevision": "",
    "logVerbosity": "normal",
    # The desktop front end's recent-device list, comma-separated ids. Empty
    # until something has been connected to; see SETTINGS_DEFAULTS' own note
    # on why it is a string rather than the first list-shaped field.
    "recentDevices": "",
}


class SettingsTest(unittest.TestCase):
    """Bridge.get_settings()/set_settings(): ~/.config/catchfree/config.json.

    Every test injects `settings_path` (or, for the one test that checks
    XDG_CONFIG_HOME itself, patches only that env var) so this suite never
    touches a real home directory -- see CLAUDE.md's ground rules.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config_path = os.path.join(self._tmp.name, "catchfree", "config.json")
        self.backend = FakeBackend()

    def _bridge(self):
        return Bridge(self.backend, settings_path=self.config_path)

    # -- reading: missing, malformed, or foreign data all degrade to defaults

    def test_get_settings_returns_defaults_when_the_file_is_missing(self):
        bridge = self._bridge()
        got = bridge.get_settings()
        self.assertTrue(got["ok"])
        json.dumps(got)
        self.assertEqual(got["settings"], DEFAULT_SETTINGS)
        # A read must not have side effects -- no file, no directory.
        self.assertFalse(os.path.exists(self.config_path))

    def test_get_settings_returns_defaults_when_the_file_is_malformed_json(self):
        os.makedirs(os.path.dirname(self.config_path))
        with open(self.config_path, "w") as fh:
            fh.write("{not valid json at all")
        got = self._bridge().get_settings()
        self.assertTrue(got["ok"])
        self.assertEqual(got["settings"], DEFAULT_SETTINGS)

    def test_get_settings_returns_defaults_when_the_json_is_not_an_object(self):
        os.makedirs(os.path.dirname(self.config_path))
        with open(self.config_path, "w") as fh:
            json.dump(["udp", "tcp"], fh)
        got = self._bridge().get_settings()
        self.assertTrue(got["ok"])
        self.assertEqual(got["settings"], DEFAULT_SETTINGS)

    def test_get_settings_never_raises_when_the_path_is_a_directory(self):
        # os.open()/open() on a directory raises IsADirectoryError -- a plain
        # OSError subclass -- and this must degrade exactly like a missing or
        # malformed file, never escape as a traceback across the wire.
        os.makedirs(self.config_path)
        got = self._bridge().get_settings()
        self.assertTrue(got["ok"])
        self.assertEqual(got["settings"], DEFAULT_SETTINGS)

    def test_get_settings_drops_unknown_keys_found_on_disk(self):
        # Simulates a hand-edited file, or one written by a future version
        # with a field this one does not know -- and, worst case, a key that
        # looks like a credential. Dropped on READ, not just on write: this
        # process must never hand an unexpected key back to the front-end
        # just because it found its way onto disk some other way.
        os.makedirs(os.path.dirname(self.config_path))
        with open(self.config_path, "w") as fh:
            json.dump({"protocol": "tcp", "password": "hunter2",
                      "futureField": "something newer"}, fh)
        got = self._bridge().get_settings()
        self.assertEqual(got["settings"]["protocol"], "tcp")
        self.assertNotIn("password", got["settings"])
        self.assertNotIn("futureField", got["settings"])
        self.assertNotIn("hunter2", json.dumps(got))

    def test_get_settings_drops_an_invalid_enum_value_found_on_disk(self):
        os.makedirs(os.path.dirname(self.config_path))
        with open(self.config_path, "w") as fh:
            json.dump({"protocol": "carrier-pigeon", "logVerbosity": "screaming"}, fh)
        got = self._bridge().get_settings()["settings"]
        self.assertEqual(got["protocol"], "auto")
        self.assertEqual(got["logVerbosity"], "normal")

    # -- writing: round trip, partial update, unknown/bad values ignored

    def test_set_settings_round_trips_every_known_field(self):
        bridge = self._bridge()
        patch = {
            "openvpnPath": "/usr/local/sbin/openvpn",
            "protocol": "tcp",
            "apiHost": "client.api.talk2m.com",
            "clientRevision": "7.0.3",
            "logVerbosity": "verbose",
            "recentDevices": "3,1,42",
        }
        put = bridge.set_settings(patch)
        self.assertTrue(put["ok"])
        self.assertEqual(put["settings"], patch)
        self.assertEqual(bridge.get_settings()["settings"], patch)
        # And a second Bridge reading the same path sees it too -- proves
        # this reached disk, not just an in-memory copy on the first Bridge.
        self.assertEqual(self._bridge().get_settings()["settings"], patch)

    def test_set_settings_is_a_partial_update(self):
        bridge = self._bridge()
        bridge.set_settings({"protocol": "tcp"})
        bridge.set_settings({"openvpnPath": "/usr/sbin/openvpn"})
        got = bridge.get_settings()["settings"]
        self.assertEqual(got["protocol"], "tcp")
        self.assertEqual(got["openvpnPath"], "/usr/sbin/openvpn")
        # Everything untouched keeps its default.
        self.assertEqual(got["logVerbosity"], "normal")

    def test_set_settings_ignores_keys_it_does_not_know(self):
        # The core security property: a future front-end bug handing this a
        # password, an SMS code, or certificate material must not persist it,
        # because this method only ever looks at keys named in
        # SETTINGS_DEFAULTS -- everything else is invisible to it.
        bridge = self._bridge()
        put = bridge.set_settings({
            "protocol": "udp",
            "password": "hunter2",
            "smsCode": "123456",
            "pvk": "-----BEGIN PRIVATE KEY-----\nbogus\n-----END PRIVATE KEY-----",
        })
        self.assertTrue(put["ok"])
        self.assertNotIn("password", put["settings"])
        self.assertNotIn("smsCode", put["settings"])
        self.assertNotIn("pvk", put["settings"])
        with open(self.config_path) as fh:
            on_disk = fh.read()
        self.assertNotIn("hunter2", on_disk)
        self.assertNotIn("123456", on_disk)
        self.assertNotIn("BEGIN PRIVATE KEY", on_disk)

    def test_set_settings_ignores_bad_values_for_the_enum_fields(self):
        bridge = self._bridge()
        bridge.set_settings({"protocol": "carrier-pigeon", "logVerbosity": "screaming"})
        got = bridge.get_settings()["settings"]
        self.assertEqual(got["protocol"], "auto")
        self.assertEqual(got["logVerbosity"], "normal")

    def test_set_settings_ignores_non_string_values(self):
        bridge = self._bridge()
        bridge.set_settings({"openvpnPath": 12345, "protocol": None})
        got = bridge.get_settings()["settings"]
        self.assertEqual(got["openvpnPath"], "")
        self.assertEqual(got["protocol"], "auto")

    def test_password_shaped_keys_are_not_part_of_the_schema(self):
        # Guards the schema itself: if a future edit ever adds "password" (or
        # any credential-shaped key) to SETTINGS_DEFAULTS, this fails loudly
        # rather than let set_settings start persisting it silently.
        got = self._bridge().get_settings()["settings"]
        for secret_key in ("password", "pvk", "privateKey", "certificate",
                           "userCertificate", "smsCode"):
            self.assertNotIn(secret_key, got)

    # -- permissions and directory creation

    def test_set_settings_creates_the_directory(self):
        self.assertFalse(os.path.isdir(os.path.dirname(self.config_path)))
        self._bridge().set_settings({"protocol": "tcp"})
        self.assertTrue(os.path.isdir(os.path.dirname(self.config_path)))

    def test_set_settings_writes_the_file_0600(self):
        self._bridge().set_settings({"protocol": "tcp"})
        mode = stat.S_IMODE(os.stat(self.config_path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_set_settings_creates_the_directory_0700(self):
        self._bridge().set_settings({"protocol": "tcp"})
        mode = stat.S_IMODE(os.stat(os.path.dirname(self.config_path)).st_mode)
        self.assertEqual(mode, 0o700)

    def test_set_settings_returns_an_envelope_instead_of_raising_on_a_write_failure(self):
        # A plain file sitting where the directory needs to be: os.makedirs
        # cannot create "catchfree/" through it, so _save_settings raises --
        # and that must become {"ok": False, "error": ...} here, not a
        # traceback, exactly like every other write on this object.
        parent = os.path.dirname(self.config_path)
        with open(parent, "w") as fh:
            fh.write("not a directory")
        got = self._bridge().set_settings({"protocol": "tcp"})
        self.assertFalse(got["ok"])
        self.assertIn("error", got)
        json.dumps(got)

    # -- XDG_CONFIG_HOME, and the default path when it is unset

    def test_get_settings_honours_xdg_config_home(self):
        with tempfile.TemporaryDirectory() as xdg_home:
            with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": xdg_home}):
                bridge = Bridge(self.backend)  # no explicit settings_path
                bridge.set_settings({"protocol": "tcp"})
            expected = os.path.join(xdg_home, "catchfree", "config.json")
            self.assertTrue(os.path.isfile(expected))

    def test_default_settings_path_falls_back_to_dot_config_when_xdg_is_unset(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ)
            env.pop("XDG_CONFIG_HOME", None)
            env["HOME"] = home
            with mock.patch.dict(os.environ, env, clear=True):
                path = bridge_module._default_settings_path()
            self.assertEqual(path, os.path.join(home, ".config", "catchfree", "config.json"))


class BackendKindTest(unittest.TestCase):
    """`backendKind`: the one thing the window decides "is any of this real?" from.

    The front end shows a permanent "fake data" marker in its topbar unless
    the snapshot names a backend it recognises as real, so this key is a
    safety property, not a debugging aid any more. It is also the ONLY way
    the window can tell -- invented devices otherwise look exactly like real
    ones, right down to having a Connect button.
    """

    def test_snapshot_names_the_backend_class(self):
        self.assertEqual(Bridge(FakeBackend()).snapshot()["backendKind"], "FakeBackend")

    def test_the_front_end_recognises_exactly_the_real_backends(self):
        """app.js's REAL_BACKEND_KINDS has to keep naming the real classes.

        A cross-language check, because the two halves cannot import each
        other: bridge.py sends `type(backend).__name__` and app.js compares
        it against a literal list. Rename either backend class, or add a
        third, and this fails -- which is the only way that drift gets
        noticed before a window silently stops warning (or starts warning
        about a real fleet).
        """
        with io.open(os.path.join(ASSETS, "app.js"), encoding="utf-8") as handle:
            source = handle.read()
        match = re.search(r"var REAL_BACKEND_KINDS = \[([^\]]*)\];", source)
        self.assertIsNotNone(match, "app.js no longer names the real backends")
        kinds = re.findall(r'"([^"]+)"', match.group(1))
        self.assertEqual(sorted(kinds),
                         sorted([DirectBackend.__name__, ServiceBackend.__name__]))
        # And the fake one is not on it, which is the whole point.
        self.assertNotIn(FakeBackend.__name__, kinds)


class SkewTests(unittest.TestCase):
    """bridge.snapshot()'s own "skew" -- the GUI's half of the daemon-version
    check the CLI does through warn_stale_service() (see tests/test_cli.py's
    WarnStaleServiceTests, which exercises the same daemon.py/service.py
    machinery from the other front end). A real daemon.Service over a real
    socket, not a description of one -- ServiceBackend is what actually
    knows how to ask a daemon for hello(), so a mock here would just be
    testing that a mock answers what it was told to.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="catchfree-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "sock")

    def _serve(self, backend_factory=lambda: FakeBackend(), methods=None):
        service = daemon.Service(backend_factory=backend_factory)
        server = daemon.serve(self.path, service)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        if methods is not None:
            patcher = mock.patch.object(
                daemon, "METHODS", tuple(m for m in daemon.METHODS if m not in methods))
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_skew_is_None_for_a_backend_that_is_not_a_service(self):
        self.assertIsNone(Bridge(FakeBackend()).snapshot()["skew"])

    def test_no_skew_against_a_current_daemon(self):
        self._serve()
        backend = ServiceBackend(self.path)
        self.addCleanup(backend.close)
        bridge = Bridge(backend)
        bridge.login("Acme", "bob", "hunter2")
        self.assertIsNone(bridge.snapshot()["skew"]["message"])
        self.assertFalse(bridge.snapshot()["skew"]["stale"])

    def test_a_missing_method_is_reported(self):
        self._serve(methods=("stats",))
        backend = ServiceBackend(self.path)
        self.addCleanup(backend.close)
        bridge = Bridge(backend)
        bridge.login("Acme", "bob", "hunter2")
        skew = bridge.snapshot()["skew"]
        self.assertTrue(skew["stale"])
        self.assertEqual(skew["missing"], ["stats"])
        self.assertIn("stats", skew["message"])

    def test_a_missing_fleet_key_is_reported_once_fleet_has_been_seen(self):
        class LastSeenlessBackend(FakeBackend):
            def fleet(self):
                return [{k: v for k, v in row.items() if k != "lastSeen"}
                        for row in super().fleet()]

        self._serve(backend_factory=lambda: LastSeenlessBackend())
        backend = ServiceBackend(self.path)
        self.addCleanup(backend.close)
        bridge = Bridge(backend)
        bridge.login("Acme", "bob", "hunter2")
        skew = bridge.snapshot()["skew"]
        self.assertTrue(skew["stale"])
        self.assertIn("lastSeen", skew["missing"])

    def test_the_skew_field_is_json_serialisable(self):
        self._serve(methods=("stats",))
        backend = ServiceBackend(self.path)
        self.addCleanup(backend.close)
        bridge = Bridge(backend)
        bridge.login("Acme", "bob", "hunter2")
        json.dumps(bridge.snapshot())

    def test_hello_is_asked_once_and_cached(self):
        # The daemon's own methods/version cannot change mid-session short of
        # an actual restart -- see bridge.py's _skew() -- so this must not
        # cost a fresh RPC on every poll the way status()/stats() do.
        self._serve()
        backend = ServiceBackend(self.path)
        self.addCleanup(backend.close)
        calls = []
        real_call = backend._call

        def counting_call(method, params=None):
            if method == "hello":
                calls.append(1)
            return real_call(method, params)

        backend._call = counting_call
        bridge = Bridge(backend)
        bridge.login("Acme", "bob", "hunter2")
        bridge.snapshot()
        bridge.snapshot()
        bridge.snapshot()
        self.assertEqual(len(calls), 1)


class DeviceLogBridgeTests(unittest.TestCase):
    """What the GUI will call. No web asset touches this yet -- that is the follow-up."""

    def setUp(self):
        self.backend = FakeBackend()
        self.backend.login("Acme", "bob", "hunter2")
        self.bridge = Bridge(self.backend)

    def test_reading_answers_an_envelope_that_json_encodes(self):
        result = self.bridge.device_log(1)
        self.assertTrue(result["ok"])
        self.assertTrue(result["result"]["lines"])
        json.dumps(result)

    def test_a_refusal_is_an_envelope_not_an_exception(self):
        result = self.bridge.device_log("NO-SUCH-SITE")
        self.assertFalse(result["ok"])
        self.assertEqual(sorted(result["error"]), sorted(bridge_module.ERROR_ENVELOPE["error"]))

    def test_a_bug_in_the_backend_is_still_an_envelope(self):
        class Boom(FakeBackend):
            def device_log(self, device_id, limit=50):
                raise RuntimeError("boom")

        backend = Boom()
        backend.login("Acme", "bob", "hunter2")
        with redirect_stderr(io.StringIO()) as err:
            result = Bridge(backend).device_log(1)
        self.assertFalse(result["ok"])
        self.assertIn("boom", err.getvalue())

    def test_writing_answers_an_envelope(self):
        result = self.bridge.add_device_log(1, "replaced the PLC battery",
                                            categories=["USERLOG"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["result"]["written"])
        json.dumps(result)

    def test_an_empty_note_reports_that_nothing_was_written(self):
        result = self.bridge.add_device_log(1, "   ")
        self.assertTrue(result["ok"], "not writing is not an error")
        self.assertFalse(result["result"]["written"])

    def test_a_refused_write_is_an_envelope(self):
        class Denied(FakeBackend):
            def add_device_log(self, device_id, message, categories=()):
                raise Talk2MError("Access denied.",
                                  fault=Fault(1002, "AccessDenied", "Access denied.",
                                              "ask an account admin", ""))

        backend = Denied()
        backend.login("Acme", "bob", "hunter2")
        result = Bridge(backend).add_device_log(1, "note")
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "AccessDenied")

    def test_the_categories_come_back_as_a_list(self):
        result = self.bridge.log_categories()
        self.assertTrue(result["ok"])
        self.assertIn("USERLOG", result["categories"])
        json.dumps(result)

    def test_the_categories_degrade_to_an_envelope_when_refused(self):
        class Denied(FakeBackend):
            def log_categories(self):
                raise Talk2MError("Access denied.")

        backend = Denied()
        backend.login("Acme", "bob", "hunter2")
        result = Bridge(backend).log_categories()
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()

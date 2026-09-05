"""catchfree/gui/bridge.py: the one seam the web layer is allowed to call.

Runs against FakeBackend only -- no network, no root, no real account, no
webview. Every value that would cross into pywebview's js_api is round-tripped
through json.dumps here, because that marshalling is the real contract: a
NamedTuple, a set, or an object with a __dict__ is a silent crash in the
window, not a Python exception anywhere visible.
"""

import io
import json
import threading
import time
import unittest
from contextlib import redirect_stderr

from catchfree import stats
from catchfree.backend import FakeBackend
from catchfree.errors import Fault, Talk2MError
from catchfree.gui.bridge import Bridge
from catchfree.session import STEPS, State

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
    future bug elsewhere would turn into a credential sitting in a webview's
    console, so the bridge is expected to defend against it anyway.
    """

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise Talk2MError("rejected password %r (code %s) for %s"
                          % (password, sms_code, user))


class BuggyLoginBackend(FakeBackend):
    """Raises a bare Exception (a bug, not an expected refusal) that happens
    to echo the password -- the diagnostic path must redact it exactly like
    the expected-fault path already does.
    """

    def login(self, account, user, password, sms_code=None, send_sms=False):
        raise RuntimeError("unexpected failure with password %r" % password)


class BlockingCallback(object):
    """A GUI callback that blocks on its first call, standing in for
    pywebview's window.evaluate_js hanging on a wedged/closed window.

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
        # The webview bridge marshals through JSON; a datetime or an Event here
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
        self.assertEqual(snap["deviceCount"], 0)
        self.assertTrue(snap["serviceOk"])

    def test_snapshot_after_login_carries_the_fleet_and_the_account(self):
        self.bridge.login("test-account", "test-user", "test-password")
        snap = self.bridge.snapshot()
        self.assertEqual(snap["account"], "test-account")
        self.assertEqual(snap["user"], "test-user")
        self.assertEqual(snap["deviceCount"], len(snap["fleet"]))
        self.assertGreater(snap["deviceCount"], 0)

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
        bridge = Bridge(BuggyBackend())
        snap = bridge.snapshot()
        json.dumps(snap)
        self.assertEqual(snap["stats"], stats.idle_stats())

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
        bridge = Bridge(BuggyBackend())
        got = bridge.disconnect()
        json.dumps(got)
        self.assertFalse(got["ok"])
        self.assertIn("boom", got["error"]["message"])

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

    def test_close_never_raises_even_when_release_refuses(self):
        class RefusingBackend(FakeBackend):
            def release(self):
                raise Talk2MError("nope")

        Bridge(RefusingBackend()).close()  # must not raise

    def test_close_never_raises_on_a_bare_bug_either(self):
        class BuggyRelease(FakeBackend):
            def release(self):
                raise RuntimeError("boom")

        Bridge(BuggyRelease()).close()  # must not raise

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
        def exploding_callback(event):
            raise RuntimeError("the GUI's JS bridge blew up")

        bridge = Bridge(FakeBackend(), on_event=exploding_callback)
        self.addCleanup(bridge.close)
        bridge.login("test-account", "test-user", "test-password")
        got = bridge.connect(DEVICE)
        self.assertTrue(got["ok"])
        self.assertEqual(got["result"]["state"], State.CONNECTED)

    def test_a_blocking_on_event_callback_does_not_block_the_caller(self):
        # DirectBackend calls _push synchronously from whichever thread is
        # draining openvpn's stdout (or the thread inside connect() itself).
        # A callback that blocks -- the next task's on_event calls pywebview's
        # window.evaluate_js, which can -- must never delay that thread, or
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


if __name__ == "__main__":
    unittest.main()

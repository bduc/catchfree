import os
import shutil
import socket
import tempfile
import threading
import unittest
from unittest import mock

from catchfree import daemon, stats
from catchfree.backend import FakeBackend, idle_status
from catchfree.errors import Talk2MError
from catchfree.service import (ServiceBackend, check_skew, describe_skew,
                              service_available, service_probe)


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
    def test_it_does_not_own_the_tunnel(self):
        self.assertFalse(self.backend.owns_tunnel)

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


class LastSeenAndConnectedUsersTests(ServiceBackendTestCase):
    """lastSeen/connectedUsers must survive the daemon socket round trip intact.

    Everything the daemon sends passes through rpc.scrub and a JSON encode/decode
    pair; a naive datetime specifically is the shape this project has been bitten
    by before (see rpc.encode's own docstring), so this is exercised end to end
    over the real socket, not just through fleet_rows in isolation.
    """

    def test_both_fields_are_present_and_typed_after_crossing_the_socket(self):
        self.backend.login("Acme", "bob", "hunter2")
        for row in self.backend.fleet():
            self.assertIn("lastSeen", row)
            self.assertIn("connectedUsers", row)
            self.assertIsInstance(row["connectedUsers"], list)
            if row["lastSeen"] is not None:
                self.assertIsInstance(row["lastSeen"], str)

    def test_connected_users_values_survive_intact(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["PUMP-7"]["connectedUsers"],
                         [{"id": 58204, "name": "Jan Peeters", "isMe": False}])
        self.assertEqual(rows["MACHINE-042"]["connectedUsers"], [])

    def test_a_last_seen_value_parses_back_to_the_same_instant(self):
        import datetime
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        direct = FakeBackend()
        direct.login("Acme", "bob", "hunter2")
        direct_rows = {row["name"]: row for row in direct.fleet()}
        got = datetime.datetime.fromisoformat(rows["MACHINE-042"]["lastSeen"])
        want = datetime.datetime.fromisoformat(direct_rows["MACHINE-042"]["lastSeen"])
        # Both sides sample FakeBackend's own clock independently, a moment
        # apart -- assert they agree to the second, not exactly.
        self.assertLess(abs((got - want).total_seconds()), 5)

    def test_dryer_2_keeps_its_none_last_seen_across_the_socket(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertIsNone(rows["DRYER-2"]["lastSeen"])


class FirmwareTests(ServiceBackendTestCase):
    """`firmware`/`firmwareStatus` must survive the daemon socket round trip
    exactly like lastSeen/connectedUsers did before them (see the class above).
    """

    def test_both_fields_are_present_and_typed_after_crossing_the_socket(self):
        self.backend.login("Acme", "bob", "hunter2")
        for row in self.backend.fleet():
            self.assertIn("firmware", row)
            self.assertIn("firmwareStatus", row)
            self.assertIsInstance(row["firmwareStatus"], dict)

    def test_a_security_upgrade_flag_survives_intact(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertTrue(rows["PUMP-7"]["firmwareStatus"]["securityUpgradeAvailable"])
        self.assertFalse(rows["MACHINE-042"]["firmwareStatus"]["securityUpgradeAvailable"])

    def test_an_unknown_firmware_stays_none_across_the_socket(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertIsNone(rows["OVEN-12"]["firmware"])
        self.assertIsNone(rows["OVEN-12"]["firmwareStatus"]["status"])


class HolderTests(ServiceBackendTestCase):
    """connectedUsers' holder shape (backend._holder: id/name/isMe) must
    survive the daemon socket round trip exactly as FakeBackend produces it --
    the free/us/named/unresolvable spread canned in backend.FAKE_DEVICES.
    """

    def test_a_free_device_has_no_holders(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["MACHINE-042"]["connectedUsers"], [])

    def test_a_named_holder_survives_the_socket(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["PUMP-7"]["connectedUsers"],
                         [{"id": 58204, "name": "Jan Peeters", "isMe": False}])

    def test_a_holder_that_is_us_survives_the_socket(self):
        from catchfree.backend import FAKE_USER_ID
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        holders = rows["OVEN-12"]["connectedUsers"]
        self.assertEqual(len(holders), 1)
        self.assertEqual(holders[0]["id"], FAKE_USER_ID)
        self.assertTrue(holders[0]["isMe"])
        self.assertIsNotNone(holders[0]["name"])

    def test_an_unresolvable_holder_survives_the_socket(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in self.backend.fleet()}
        holders = rows["LINE-3"]["connectedUsers"]
        self.assertEqual(len(holders), 1)
        self.assertIsNone(holders[0]["name"])
        self.assertFalse(holders[0]["isMe"])

    def test_holder_shape_matches_a_direct_fake(self):
        # Shape parity across the backends this task requires: what crosses
        # the socket must be exactly what a FakeBackend in this same process
        # would have produced.
        self.backend.login("Acme", "bob", "hunter2")
        direct = FakeBackend()
        direct.login("Acme", "bob", "hunter2")
        service_rows = {row["name"]: row for row in self.backend.fleet()}
        direct_rows = {row["name"]: row for row in direct.fleet()}
        self.assertEqual(service_rows["PUMP-7"]["connectedUsers"],
                         direct_rows["PUMP-7"]["connectedUsers"])
        self.assertEqual(service_rows["OVEN-12"]["connectedUsers"],
                         direct_rows["OVEN-12"]["connectedUsers"])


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

    def test_probe_reports_up_and_down(self):
        self.assertEqual(service_probe(self.path), "up")
        self.assertEqual(service_probe(os.path.join(self.dir, "nope")), "down")

    def test_probe_tells_denied_apart_from_down(self):
        # A PermissionError means the socket exists and something is
        # listening -- the service is fine, this caller just is not
        # authorized (group membership not yet applied). That is a different
        # fix than "nothing is listening here", so it must not collapse to
        # the same "down" as a missing socket.
        with mock.patch("socket.socket.connect", side_effect=PermissionError):
            self.assertEqual(service_probe(self.path), "denied")
            self.assertFalse(service_available(self.path),
                             "service_available's truthiness must still work")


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


class StatsTests(ServiceBackendTestCase):
    def test_idle_stats_before_connecting(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(self.backend.stats(), stats.idle_stats())

    def test_connected_stats_have_the_declared_shape(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        got = self.backend.stats()
        self.assertEqual(set(got), set(stats.STATS_KEYS))

    def test_a_stranger_cannot_read_stats(self):
        # Statistics describe the tunnel this session holds, so they get the
        # same owner-only gate as fleet/logs/dump, not status's redact-and-allow
        # treatment.
        self.backend.login("Acme", "bob", "hunter2")
        self.service._owner = daemon.Peer(pid=1, uid=os.getuid() + 1, gid=0)
        with self.assertRaises(Talk2MError):
            self.backend.stats()


class TunnelSurvivalTests(ServiceBackendTestCase):
    def test_the_tunnel_outlives_the_client(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        self.backend.close()
        other = ServiceBackend(self.path)
        self.addCleanup(other.close)
        self.assertEqual(other.status()["state"], "connected")

    def test_release_leaves_the_daemons_session_alone(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect("MACHINE-042")
        self.backend.release()
        other = ServiceBackend(self.path)
        self.addCleanup(other.close)
        self.assertEqual(other.status()["state"], "connected",
                         "release ended the session the daemon was holding")


class SkewTests(ServiceBackendTestCase):
    """A stale catchfreed, simulated for real: a daemon.Service over a real
    socket with a method removed from its own METHODS, or an older
    __version__, exactly as an installed-but-not-reinstalled daemon looks
    from a newer client's end of the wire. See cli.py's warn_stale_service
    and gui/bridge.py's _skew() for the two front ends built on check_skew()/
    describe_skew().
    """

    def test_hello_reports_the_daemons_own_methods_and_version(self):
        self.backend.login("Acme", "bob", "hunter2")
        hello = self.backend.hello()
        self.assertIn("stats", hello["methods"])
        self.assertEqual(hello["version"], daemon.__version__)

    def test_no_skew_against_a_daemon_running_this_same_build(self):
        self.backend.login("Acme", "bob", "hunter2")
        skew = check_skew(self.backend.hello())
        self.assertFalse(skew.stale)
        self.assertIsNone(describe_skew(skew))

    def test_a_missing_method_is_detected_and_described(self):
        with mock.patch.object(daemon, "METHODS",
                              tuple(m for m in daemon.METHODS if m != "stats")):
            self.backend.login("Acme", "bob", "hunter2")
            skew = check_skew(self.backend.hello())
        self.assertTrue(skew.stale)
        self.assertEqual(skew.missing_methods, ("stats",))
        message = describe_skew(skew)
        self.assertIn("support: stats.", message)
        self.assertIn("sudo systemctl restart catchfreed", message)

    def test_a_call_to_the_missing_method_itself_names_the_real_cause(self):
        # Point 3 of the task this implements: not "unknown method 'stats'
        # (code None)" any more -- the actual cause and the fix.
        with mock.patch.object(daemon, "METHODS",
                              tuple(m for m in daemon.METHODS if m != "stats")):
            self.backend.login("Acme", "bob", "hunter2")
            with self.assertRaises(Talk2MError) as caught:
                self.backend.stats()
        self.assertIn("does not support 'stats' yet", str(caught.exception))
        self.assertEqual(caught.exception.fault.name, "UnknownMethod")
        self.assertIn("sudo systemctl restart catchfreed", caught.exception.fault.hint)

    def test_a_missing_fleet_key_is_detected_from_real_rows(self):
        self.backend.login("Acme", "bob", "hunter2")
        rows = self.backend.fleet()
        # What a daemon whose fleet_rows() predates lastSeen/connectedUsers
        # would actually send back -- built from a REAL round trip's rows,
        # not a hand-written fixture, so this is exercising the same shape
        # the daemon really produces minus the two fields.
        old_rows = [{k: v for k, v in row.items() if k not in ("lastSeen", "connectedUsers")}
                   for row in rows]
        skew = check_skew(self.backend.hello(), rows=old_rows)
        self.assertEqual(sorted(skew.missing_fleet_keys), ["connectedUsers", "lastSeen"])
        message = describe_skew(skew)
        self.assertIn("lastSeen", message)
        self.assertIn("connectedUsers", message)

    def test_an_empty_fleet_answers_nothing_about_missing_keys(self):
        # No row to inspect is not evidence the daemon is fine -- see
        # fleet_key_skew()'s own docstring -- so this must not be mistaken
        # for "current".
        self.backend.login("Acme", "bob", "hunter2")
        skew = check_skew(self.backend.hello(), rows=[])
        self.assertEqual(skew.missing_fleet_keys, ())

    def test_a_bare_version_difference_with_nothing_missing_is_still_reported(self):
        with mock.patch.object(daemon, "__version__", "0.0.1"):
            self.backend.login("Acme", "bob", "hunter2")
            skew = check_skew(self.backend.hello())
        self.assertTrue(skew.stale)
        self.assertEqual(skew.missing, ())
        message = describe_skew(skew)
        self.assertIn("0.0.1", message)


class DeviceLogOverTheSocketTests(ServiceBackendTestCase):
    def setUp(self):
        super().setUp()
        self.backend.login("Acme", "bob", "hunter2")

    def _rpc_names(self):
        """Every method name this client actually puts on the wire, from now on."""
        seen = []
        original = self.backend._call

        def spy(method, params=None):
            seen.append(method)
            return original(method, params)

        self.backend._call = spy
        return seen

    def test_reading_matches_what_a_direct_fake_would_answer(self):
        direct = FakeBackend()
        direct.login("Acme", "bob", "hunter2")
        self.assertEqual(self.backend.device_log(1), direct.device_log(1))

    def test_free_form_text_crosses_the_socket_intact(self):
        # Log text is whatever a person typed. Newlines, quotes, backslashes,
        # colons and non-ASCII all have to survive JSON both ways, unchanged.
        note = 'ligne "d\'essai": remplacé le\nrelais 24V \\ 50% — ok ✓'
        self.assertTrue(self.backend.add_device_log(1, note)["written"])
        lines = self.backend.device_log(1)["lines"]
        self.assertTrue(any(note in line for line in lines),
                        "the note did not survive the round trip: %r" % (lines,))

    def test_the_write_result_crosses_intact(self):
        result = self.backend.add_device_log(1, "  swapped the battery  ",
                                             categories=["USERLOG"])
        self.assertEqual(result, {"written": True, "deviceId": 1,
                                  "message": "swapped the battery",
                                  "categories": ["USERLOG"]})

    def test_an_empty_note_never_even_reaches_the_socket(self):
        seen = self._rpc_names()
        for message in ("", "   ", "\n", None, 7):
            self.assertFalse(self.backend.add_device_log(1, message)["written"])
        self.assertEqual(seen, [], "an empty note was sent to the root daemon")

    def test_the_categories_cross_the_socket(self):
        self.assertIn("USERLOG", self.backend.log_categories())

    def test_a_stranger_cannot_read_or_write_the_log(self):
        self.service._owner = daemon.Peer(pid=1, uid=os.getuid() + 1, gid=0)
        with self.assertRaises(Talk2MError):
            self.backend.device_log(1)
        with self.assertRaises(Talk2MError):
            self.backend.add_device_log(1, "note")
        with self.assertRaises(Talk2MError):
            self.backend.log_categories()

    def test_a_failing_log_call_leaves_the_tunnel_alone(self):
        self.backend.connect("MACHINE-042")
        with self.assertRaises(Talk2MError):
            self.backend.device_log("NO-SUCH-SITE")
        self.assertEqual(self.backend.status()["state"], "connected")
        self.assertEqual(len(self.backend.fleet()), 5)
        self.backend.disconnect()

    def test_no_category_still_defaults_to_userlog_across_the_socket(self):
        # The default lives in backend.default_log_category(), which runs
        # inside the daemon's own FakeBackend -- this confirms the choice it
        # makes survives the round trip back out, not just that the daemon
        # made one.
        result = self.backend.add_device_log(1, "no category named")
        self.assertEqual(result["categories"], ["USERLOG"])

    def test_the_base64_line_decodes_and_the_raw_form_survives_the_socket(self):
        # LINE-3 carries the one fixture line that actually came off a real
        # account (see backend.py's FAKE_DEVICE_LOG comment). This is the
        # read-side fix -- decode_log_line(), run inside the daemon -- crossing
        # the same JSON-over-a-socket boundary every other value here does.
        direct = FakeBackend()
        direct.login("Acme", "bob", "hunter2")
        block = self.backend.device_log("LINE-3")
        self.assertEqual(block, direct.device_log("LINE-3"))
        self.assertIn(
            "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:Test",
            block["lines"])
        self.assertIn(
            "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:VGVzdA==",
            block["rawLines"])


if __name__ == "__main__":
    unittest.main()

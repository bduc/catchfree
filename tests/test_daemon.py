import os
import shutil
import socket
import tempfile
import unittest
from unittest import mock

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

    def test_unknown_method_carries_a_fault_named_UnknownMethod(self):
        # ServiceBackend._call() rewrites this into the actual "the service
        # is behind" message and hint (see catchfree/service.py), but only
        # for a fault it can recognise by name -- a bare Talk2MError with no
        # fault, or one named "Error", would leave that rewrite with nothing
        # to key off. This is what makes the rewrite possible at all.
        service = make_service()
        with self.assertRaises(Talk2MError) as caught:
            service.call("rm_rf", {}, ALICE)
        self.assertEqual(caught.exception.fault.name, "UnknownMethod")

    def test_a_method_this_daemon_no_longer_advertises_is_also_UnknownMethod(self):
        # The realistic case this whole feature is about: not a typo, but a
        # perfectly good method name from a client newer than this daemon's
        # own METHODS -- see service.py's METHODS/ServiceSkew for the client
        # side of the same comparison.
        service = make_service()
        with mock.patch.object(daemon, "METHODS", ("hello", "login")):
            with self.assertRaises(Talk2MError) as caught:
                service.call("stats", {}, ALICE)
        self.assertEqual(caught.exception.fault.name, "UnknownMethod")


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

    def test_a_second_login_does_not_orphan_a_live_tunnel(self):
        # The CLI logs in on every invocation, so `catchfree status` in a second
        # terminal must not replace the session holding the tunnel.
        service = make_service()
        service.call("login", CREDS, ALICE)
        service.call("connect", {"device": "MACHINE-042"}, ALICE)
        service.call("login", CREDS, ALICE)
        self.assertEqual(service.call("status", {}, ALICE)["state"], "connected",
                         "the second login dropped the live tunnel")

    def test_a_login_under_different_credentials_is_refused_while_connected(self):
        service = make_service()
        service.call("login", CREDS, ALICE)
        service.call("connect", {"device": "MACHINE-042"}, ALICE)
        with self.assertRaises(Talk2MError):
            service.call("login", dict(CREDS, user="someone-else"), ALICE)
        self.assertEqual(service.call("status", {}, ALICE)["state"], "connected")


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

    def test_an_owner_without_a_backend_does_not_lock_everyone_out(self):
        service = make_service()
        service.call("login", CREDS, ALICE)
        with service._lock:
            service._backend = None          # the torn-down-session interleave
        with self.assertRaises(Talk2MError):
            service.call("fleet", {}, ALICE)
        self.assertIsNone(service.owner, "the stale owner was not cleared")
        self.assertTrue(service.call("login", CREDS, BOB)["fleet"],
                        "another user could not take the session afterwards")

    def test_logout_forgets_the_previous_owners_event_log(self):
        service = make_service()
        service.call("login", CREDS, ALICE)
        service.call("connect", {"device": "MACHINE-042"}, ALICE)
        service.call("logout", {}, ALICE)
        service.call("login", dict(CREDS, password="bobs"), BOB)
        self.assertEqual(service.call("logs", {}, BOB), [],
                         "the new owner can read the previous owner's events")

    def test_logs_come_back_as_frames_not_namedtuples(self):
        self.service.call("connect", {"device": "MACHINE-042"}, ALICE)
        entries = self.service.call("logs", {}, ALICE)
        self.assertTrue(entries)
        self.assertEqual(sorted(entries[0]), ["detail", "message", "status", "step"])

    def test_shutdown_logs_the_session_out(self):
        service = make_service()
        service.call("login", CREDS, ALICE)
        service.call("connect", {"device": "MACHINE-042"}, ALICE)
        service.shutdown()
        self.assertIsNone(service.owner)
        self.assertEqual(service.call("status", {}, ALICE)["state"], "idle")

    def test_shutdown_is_safe_to_call_twice_and_when_idle(self):
        service = make_service()
        service.shutdown()
        service.call("login", CREDS, ALICE)
        service.shutdown()
        service.shutdown()
        self.assertIsNone(service.owner)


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
        for method, params in (("fleet", {}), ("logs", {}), ("dump", {}),
                               ("stats", {}),
                               ("device_log", {"device": 1}),
                               ("log_categories", {}),
                               ("add_device_log", {"device": 1, "message": "note"})):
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

        blocked = []

        def blocking_require_owner(peer):
            result = original(peer)
            if not blocked:
                blocked.append(True)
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


class RecordingLogBackend(FakeBackend):
    """Records every add_device_log the daemon actually makes."""

    def __init__(self):
        super().__init__()
        self.writes = []

    def add_device_log(self, device_id, message, categories=()):
        self.writes.append((device_id, message, list(categories)))
        return super().add_device_log(device_id, message, categories=categories)


class DeviceLogMethodTests(unittest.TestCase):
    def setUp(self):
        self.backend = RecordingLogBackend()
        self.service = daemon.Service(backend_factory=lambda: self.backend)
        self.service.call("login", CREDS, ALICE)

    def test_the_three_methods_are_advertised(self):
        methods = self.service.call("hello", {}, ALICE)["methods"]
        for name in ("device_log", "add_device_log", "log_categories"):
            self.assertIn(name, methods)

    def test_the_owner_can_read_a_device_log(self):
        block = self.service.call("device_log", {"device": 1}, ALICE)
        self.assertEqual(block["deviceId"], 1)
        self.assertTrue(block["lines"])

    def test_a_read_needs_a_device(self):
        with self.assertRaises(Talk2MError):
            self.service.call("device_log", {}, ALICE)

    def test_a_write_needs_a_device(self):
        with self.assertRaises(Talk2MError):
            self.service.call("add_device_log", {"message": "note"}, ALICE)
        self.assertEqual(self.backend.writes, [])

    def test_the_owner_can_write_one_note(self):
        result = self.service.call(
            "add_device_log",
            {"device": 1, "message": "replaced the PLC battery", "categories": ["USERLOG"]},
            ALICE)
        self.assertTrue(result["written"])
        self.assertEqual(self.backend.writes,
                         [(1, "replaced the PLC battery", ["USERLOG"])])

    def test_an_empty_note_never_becomes_a_write(self):
        before = self.service.call("device_log", {"device": 1}, ALICE)["lines"]
        for message in ("", "   ", None, 42, ["a"]):
            result = self.service.call("add_device_log",
                                       {"device": 1, "message": message}, ALICE)
            self.assertFalse(result["written"], "%r was written" % (message,))
        self.assertEqual(self.service.call("device_log", {"device": 1}, ALICE)["lines"],
                         before, "an empty note changed the log")

    def test_categories_that_are_not_a_list_are_refused_not_coerced(self):
        with self.assertRaises(Talk2MError):
            self.service.call("add_device_log",
                              {"device": 1, "message": "note", "categories": "USERLOG"},
                              ALICE)
        self.assertEqual(self.backend.writes, [])

    def test_a_stranger_cannot_write_a_note(self):
        with self.assertRaises(Talk2MError):
            self.service.call("add_device_log",
                              {"device": 1, "message": "note"}, BOB)
        self.assertEqual(self.backend.writes, [],
                         "a non-owner reached the one write this project makes")

    def test_the_categories_are_readable_by_the_owner(self):
        self.assertIn("USERLOG", self.service.call("log_categories", {}, ALICE))

    def test_a_crafted_method_name_never_reaches_an_attribute(self):
        # The dispatch gate is METHODS, not getattr on whatever arrived.
        for name in ("_require_owner", "do_add_device_log", "add_device_log ",
                     "__class__", "shutdown"):
            with self.assertRaises(Talk2MError, msg="%r was dispatched" % name):
                self.service.call(name, {}, ALICE)


if __name__ == "__main__":
    unittest.main()

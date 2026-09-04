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

    def test_subscribe_checks_and_attaches_atomically(self):
        # If the check and the append are separate acquisitions, a logout landing
        # between them attaches a subscriber to a session nobody authorized.
        #
        # Weak guard, empirically: reverted subscribe() to the pre-fix
        # two-acquisition form (_require_owner(peer); ...; add_subscriber())
        # and ran this test 20 times -- 0/20 failed. The barrier only
        # synchronizes the start of the race; it does not force the logout's
        # internal lock acquisition to land inside subscribe()'s window, so
        # on this machine the two threads never actually interleave badly
        # within 20 tries. Left as documentation, not tightened to go red --
        # do not treat a pass here as proof the atomicity fix is unnecessary.
        import threading
        service = make_service()
        service.call("login", CREDS, ALICE)
        barrier = threading.Barrier(2, timeout=5)

        def logout_soon():
            barrier.wait()
            service.call("logout", {}, ALICE)

        helper = threading.Thread(target=logout_soon, daemon=True)
        helper.start()
        barrier.wait()
        try:
            sub = service.subscribe(ALICE)
        except Talk2MError:
            sub = None          # lost the race cleanly, which is the correct outcome
        else:
            # subscribe() attaches under the same lock as the ownership check
            # (Fix 1), so if it did not raise, the attach already happened at
            # the moment it returned. Checking this only after the concurrent
            # logout has also fully finished (it unconditionally clears
            # _subscribers on the way out, same as any other logout) would
            # make this branch impossible to observe rather than racy.
            self.assertIn(sub, service._subscribers,
                          "subscribe returned a subscriber that was not attached")
        helper.join(5)
        service.call("login", dict(CREDS, password="bobs"), BOB)
        service.call("connect", {"device": "MACHINE-042"}, BOB)
        if sub is not None:
            self.assertIsNone(sub.get(0),
                              "a subscription attached around a logout saw the next session")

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

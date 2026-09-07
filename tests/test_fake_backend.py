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

    def test_fleet_requires_login_like_the_real_backend_does(self):
        # Mirrors DirectBackend.fleet()'s own _require_session() call.
        # bridge.py's login-discovery probe (Bridge._probe_logged_in) relies
        # on exactly this: fleet() raising when there is no session is how it
        # tells "a session already exists" from "nobody is logged in" without
        # a dedicated daemon method for the question.
        with self.assertRaises(Talk2MError):
            self.backend.fleet()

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

    def test_status_keys_match_the_real_session_in_every_state(self):
        # The GUI is built against this fake. If its status shape drifts from
        # ConnectSession's, the GUI works in development and KeyErrors in the
        # field -- which is the one thing this fake exists to prevent.
        from catchfree.session import ConnectSession
        real_keys = set(ConnectSession(api=None).status())
        self.assertEqual(set(self.backend.status()), real_keys)
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(set(self.backend.status()), real_keys)
        self.backend.connect(1)
        self.assertEqual(set(self.backend.status()), real_keys)
        self.backend.disconnect()
        self.assertEqual(set(self.backend.status()), real_keys)

    def test_the_connecting_state_is_observable(self):
        seen = []
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.subscribe(lambda event: seen.append(self.backend.status()["state"]))
        self.backend.connect(1)
        self.assertIn("connecting", seen)

    def test_connecting_twice_is_refused(self):
        self.backend.login("Acme", "bob", "hunter2")
        self.backend.connect(1)
        with self.assertRaises(Talk2MError):
            self.backend.connect(3)

    def test_a_second_connect_during_the_sequence_is_refused(self):
        # The realistic double-click: the first connect is still stepping, the
        # spinner is up, the button was not disabled yet. The real session
        # refuses on state, not on having finished.
        self.backend.login("Acme", "bob", "hunter2")
        refused = []

        def reenter(event):
            if event.step == "tunnel" and event.status == "ok" and not refused:
                try:
                    self.backend.connect(3)
                    refused.append(False)
                except Talk2MError:
                    refused.append(True)

        self.backend.subscribe(reenter)
        self.backend.connect(1)
        self.assertEqual(refused, [True],
                         "a connect during CONNECTING must be refused")

    def test_connect_accepts_a_name_or_an_id_like_the_real_client(self):
        # Talk2M.find_device matches either; the CLI passes whatever the user
        # typed straight through, so the fake has to accept both or the CLI
        # cannot be exercised against it at all.
        self.backend.login("Acme", "bob", "hunter2")
        self.assertEqual(self.backend.connect("MACHINE-042")["device"]["id"], 1)
        self.backend.disconnect()
        self.assertEqual(self.backend.connect("1")["device"]["id"], 1)
        self.backend.disconnect()
        self.assertEqual(self.backend.connect(1)["device"]["id"], 1)

    def test_status_fills_in_progressively_like_the_real_session(self):
        self.backend.login("Acme", "bob", "hunter2")
        seen = {}

        def record(event):
            if event.status == "ok":
                seen[event.step] = self.backend.status()

        self.backend.subscribe(record)
        self.backend.connect(1)
        self.assertIsNone(seen["endpoint"]["ifname"],
                          "there is no interface before the tunnel is up")
        self.assertEqual(seen["tunnel"]["ifname"], "tap0")
        self.assertIsNone(seen["tunnel"]["gateway"],
                          "there is no gateway before the device connects")
        self.assertEqual(seen["device"]["gateway"], "10.219.12.30")
        self.assertEqual(seen["endpoint"]["routes"], [])
        self.assertTrue(seen["route"]["routes"])


if __name__ == "__main__":
    unittest.main()

import os
import shutil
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

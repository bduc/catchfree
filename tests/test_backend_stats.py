import unittest

from catchfree import stats
from catchfree.backend import Backend, FakeBackend


class InterfaceTest(unittest.TestCase):
    def test_stats_is_part_of_the_interface(self):
        self.assertTrue(hasattr(Backend, "stats"))
        self.assertIn("stats", Backend.__abstractmethods__)


class FakeBackendStatsTest(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.backend.login("test-account", "test-user", "test-password")

    def test_idle_stats_before_connecting(self):
        self.assertEqual(self.backend.stats(), stats.idle_stats())

    def test_connected_stats_have_the_declared_shape(self):
        self.backend.connect("MACHINE-042")
        got = self.backend.stats()
        self.assertEqual(set(got), set(stats.STATS_KEYS))

    def test_connected_stats_name_the_interface_status_reports(self):
        self.backend.connect("MACHINE-042")
        self.assertEqual(self.backend.stats()["ifname"],
                         self.backend.status()["ifname"])

    def test_totals_only_grow_while_connected(self):
        self.backend.connect("MACHINE-042")
        first = self.backend.stats()
        second = self.backend.stats()
        self.assertGreaterEqual(second["rxBytes"], first["rxBytes"])
        self.assertGreaterEqual(second["txBytes"], first["txBytes"])

    def test_disconnect_returns_to_idle_stats(self):
        self.backend.connect("MACHINE-042")
        self.backend.disconnect()
        self.assertEqual(self.backend.stats(), stats.idle_stats())

    def test_fake_reports_a_plausible_rtt(self):
        # The GUI's latency readout needs something to render in fake mode.
        self.backend.connect("MACHINE-042")
        rtt = self.backend.stats()["rtt"]
        self.assertIsNotNone(rtt)
        self.assertTrue(0 < rtt < 2000)


if __name__ == "__main__":
    unittest.main()

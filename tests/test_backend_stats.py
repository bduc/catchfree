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
        # A real clock's resolution is not enough to force elapsed time between
        # two back-to-back calls, so assertGreaterEqual would still pass for a
        # frozen implementation that never advances. Inject a controllable
        # clock instead, so growth is actually forced and actually checked.
        now = [1000.0]
        backend = FakeBackend(clock=lambda: now[0])
        backend.login("test-account", "test-user", "test-password")
        backend.connect("MACHINE-042")
        first = backend.stats()
        now[0] += 5.0
        second = backend.stats()
        self.assertGreater(second["rxBytes"], first["rxBytes"])
        self.assertGreater(second["txBytes"], first["txBytes"])

    def test_disconnect_returns_to_idle_stats(self):
        self.backend.connect("MACHINE-042")
        self.backend.disconnect()
        self.assertEqual(self.backend.stats(), stats.idle_stats())

    def test_disconnect_actually_clears_the_sampling_baseline(self):
        # The assertion above only proves state detection: idle_stats() comes
        # back regardless of whether the baseline was cleared, because the
        # not-connected branch returns it unconditionally. Observe the reset
        # itself: reconnecting must start a fresh "first sample" (rate is
        # None), not carry the old connection's baseline forward.
        self.backend.connect("MACHINE-042")
        self.backend.stats()  # consume the first-sample-has-no-rate window
        self.backend.disconnect()
        self.backend.stats()  # the idle poll that actually triggers the reset
        self.backend.connect("MACHINE-042")
        fresh = self.backend.stats()
        self.assertIsNone(fresh["rxRate"], "the baseline survived the disconnect")
        self.assertIsNone(fresh["txRate"])

    def test_first_sample_after_connecting_has_no_rate(self):
        # stats.Sampler deliberately withholds a rate on the first sample of a
        # real connection, because there is no baseline yet -- reporting 0 B/s
        # would be a lie. A GUI built only against fake mode must see the same
        # contract, or it will never exercise this path until it hits a real
        # tunnel.
        self.backend.connect("MACHINE-042")
        first = self.backend.stats()
        self.assertIsNone(first["rxRate"])
        self.assertIsNone(first["txRate"])

    def test_second_sample_has_a_rate(self):
        self.backend.connect("MACHINE-042")
        self.backend.stats()
        second = self.backend.stats()
        self.assertIsNotNone(second["rxRate"])
        self.assertIsNotNone(second["txRate"])

    def test_fake_reports_a_plausible_rtt(self):
        # The GUI's latency readout needs something to render in fake mode.
        self.backend.connect("MACHINE-042")
        rtt = self.backend.stats()["rtt"]
        self.assertIsNotNone(rtt)
        self.assertTrue(0 < rtt < 2000)


if __name__ == "__main__":
    unittest.main()

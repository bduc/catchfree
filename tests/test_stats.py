import os
import shutil
import tempfile
import unittest

from catchfree import stats


def write_counters(root, ifname, **values):
    path = os.path.join(root, ifname, "statistics")
    os.makedirs(path, exist_ok=True)
    for key, value in values.items():
        with open(os.path.join(path, key), "w") as handle:
            handle.write("%d\n" % value)


class ReadCountersTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)

    def test_reads_every_counter_as_an_int(self):
        write_counters(self.root, "tap0", rx_bytes=1024, tx_bytes=2048,
                       rx_packets=8, tx_packets=9, rx_dropped=1, tx_dropped=2)
        got = stats.read_counters("tap0", root=self.root)
        self.assertEqual(got, {"rxBytes": 1024, "txBytes": 2048, "rxPackets": 8,
                               "txPackets": 9, "rxDropped": 1, "txDropped": 2})

    def test_missing_interface_is_none_not_an_error(self):
        self.assertIsNone(stats.read_counters("tap9", root=self.root))

    def test_a_missing_single_counter_reads_zero(self):
        # Not every driver exposes every file; one absent counter must not
        # lose the five that are there.
        write_counters(self.root, "tap0", rx_bytes=10, tx_bytes=20,
                       rx_packets=1, tx_packets=2, rx_dropped=0)
        got = stats.read_counters("tap0", root=self.root)
        self.assertEqual(got["txDropped"], 0)
        self.assertEqual(got["rxBytes"], 10)

    def test_no_counters_readable_is_none_not_all_zero(self):
        # The directory can outlive the interface for a moment (the daemon
        # tears the tap device down while a poll is mid-read). If not one of
        # the six files could be read, that is a gone interface, not one
        # pushing zero traffic -- returning an all-zero dict here would be a
        # lie the caller cannot tell from the real thing.
        os.makedirs(os.path.join(self.root, "tap0", "statistics"))
        self.assertIsNone(stats.read_counters("tap0", root=self.root))


class SamplerTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.now = 1000.0
        self.sampler = stats.Sampler(clock=lambda: self.now)

    def counters(self, **kw):
        base = dict(rx_bytes=0, tx_bytes=0, rx_packets=0,
                    tx_packets=0, rx_dropped=0, tx_dropped=0)
        base.update(kw)
        write_counters(self.root, "tap0", **base)

    def test_first_sample_has_totals_but_no_rate(self):
        # There is nothing to difference against yet; reporting 0 B/s would be
        # a lie and reporting the total as a rate would be a worse one.
        self.counters(rx_bytes=5000, tx_bytes=1000)
        got = self.sampler.sample("tap0", root=self.root)
        self.assertEqual(got["rxBytes"], 5000)
        self.assertIsNone(got["rxRate"])
        self.assertIsNone(got["txRate"])

    def test_second_sample_differences_into_bytes_per_second(self):
        self.counters(rx_bytes=1000, tx_bytes=500)
        self.sampler.sample("tap0", root=self.root)
        self.now += 2.0
        self.counters(rx_bytes=3000, tx_bytes=1500)
        got = self.sampler.sample("tap0", root=self.root)
        self.assertEqual(got["rxRate"], 1000.0)   # 2000 bytes over 2s
        self.assertEqual(got["txRate"], 500.0)

    def test_counter_reset_does_not_report_a_negative_rate(self):
        # tap0 goes away and comes back: counters restart at zero. A negative
        # rate would render as a nonsense number in the UI.
        self.counters(rx_bytes=9000, tx_bytes=9000)
        self.sampler.sample("tap0", root=self.root)
        self.now += 1.0
        self.counters(rx_bytes=10, tx_bytes=10)
        got = self.sampler.sample("tap0", root=self.root)
        self.assertIsNone(got["rxRate"])
        self.assertEqual(got["rxBytes"], 10)

    def test_zero_elapsed_does_not_divide_by_zero(self):
        self.counters(rx_bytes=1000)
        self.sampler.sample("tap0", root=self.root)
        self.counters(rx_bytes=2000)          # same clock value
        got = self.sampler.sample("tap0", root=self.root)
        self.assertIsNone(got["rxRate"])

    def test_switching_interface_discards_the_previous_baseline(self):
        # Differencing tap0's counters against tap1's would invent traffic.
        # tap1's counter is deliberately LARGER than tap0's baseline: if the
        # ifname check were missing, delta >= 0 would let this sail through
        # the reset guard and report a fabricated 100000 B/s rate instead of
        # None. (A smaller tap1 counter wouldn't discriminate: it would be
        # caught by the negative-delta reset guard regardless of whether the
        # ifname check exists.)
        self.counters(rx_bytes=100000)
        self.sampler.sample("tap0", root=self.root)
        self.now += 1.0
        write_counters(self.root, "tap1", rx_bytes=200000, tx_bytes=200000,
                       rx_packets=0, tx_packets=0, rx_dropped=0, tx_dropped=0)
        got = self.sampler.sample("tap1", root=self.root)
        self.assertIsNone(got["rxRate"])

    def test_vanished_interface_reports_idle_rather_than_stale_totals(self):
        self.counters(rx_bytes=1000)
        self.sampler.sample("tap0", root=self.root)
        shutil.rmtree(os.path.join(self.root, "tap0"))
        got = self.sampler.sample("tap0", root=self.root)
        self.assertEqual(got, stats.idle_stats())

    def test_no_interface_name_is_idle(self):
        self.assertEqual(self.sampler.sample(None, root=self.root),
                         stats.idle_stats())


class ShapeTest(unittest.TestCase):
    def test_idle_stats_has_every_declared_key(self):
        self.assertEqual(set(stats.idle_stats()), set(stats.STATS_KEYS))

    def test_a_live_sample_has_exactly_the_same_keys(self):
        # Shape parity: the GUI renders one template in every state.
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        write_counters(root, "tap0", rx_bytes=1, tx_bytes=1, rx_packets=1,
                       tx_packets=1, rx_dropped=0, tx_dropped=0)
        got = stats.Sampler().sample("tap0", root=root)
        self.assertEqual(set(got), set(stats.idle_stats()))


class PingTest(unittest.TestCase):
    IPUTILS = (
        "PING 10.28.70.1 (10.28.70.1) 56(84) bytes of data.\n"
        "64 bytes from 10.28.70.1: icmp_seq=1 ttl=63 time=41.2 ms\n"
        "\n--- 10.28.70.1 ping statistics ---\n"
        "1 packets transmitted, 1 received, 0% packet loss, time 0ms\n"
        "rtt min/avg/max/mdev = 41.203/41.203/41.203/0.000 ms\n")

    LOST = ("PING 10.28.70.1 (10.28.70.1) 56(84) bytes of data.\n"
            "\n--- 10.28.70.1 ping statistics ---\n"
            "1 packets transmitted, 0 received, 100% packet loss, time 0ms\n")

    def test_parses_rtt_and_loss(self):
        self.assertEqual(stats.parse_ping(self.IPUTILS), (41.203, 0.0))

    def test_total_loss_has_loss_but_no_rtt(self):
        self.assertEqual(stats.parse_ping(self.LOST), (None, 100.0))

    def test_garbage_is_two_nones_not_an_exception(self):
        self.assertEqual(stats.parse_ping("ping: command not found"), (None, None))

    def test_probe_returns_nones_when_ping_is_missing(self):
        self.assertEqual(
            stats.probe_rtt("10.0.0.1", runner=lambda argv, timeout: None),
            (None, None))

    def test_probe_never_shells_out_without_an_address(self):
        calls = []
        stats.probe_rtt(None, runner=lambda argv, timeout: calls.append(argv))
        self.assertEqual(calls, [])

    def test_probe_passes_numeric_and_bounded_flags(self):
        seen = {}

        def runner(argv, timeout):
            seen["argv"] = argv
            return self.IPUTILS

        rtt, loss = stats.probe_rtt("10.28.70.1", runner=runner)
        self.assertEqual(rtt, 41.203)
        self.assertEqual(loss, 0.0)
        self.assertIn("-n", seen["argv"])      # no reverse DNS on a VPN link
        self.assertIn("-c", seen["argv"])
        self.assertIn("-W", seen["argv"])

    def test_run_ping_pins_the_c_locale(self):
        # PING_RE expects a dot for the rtt decimal separator. Under a
        # locale that uses a comma (French, as on the primary user's
        # Belgian system), the rtt would silently fail to parse. Pin LC_ALL
        # so `ping`'s output is locale-independent, without stripping the
        # rest of the environment (PATH included).
        seen = {}

        class FakeProc(object):
            def communicate(self, timeout=None):
                return b"", None

            def kill(self):
                pass

        def fake_popen(argv, stdout=None, stderr=None, env=None):
            seen["env"] = env
            return FakeProc()

        stats._run_ping(["ping", "-n", "-c", "1", "10.0.0.1"], 3,
                        popen=fake_popen)
        self.assertEqual(seen["env"]["LC_ALL"], "C")
        self.assertIn("PATH", seen["env"])


if __name__ == "__main__":
    unittest.main()

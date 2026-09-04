import ipaddress
import unittest

from catchfree.vpn import parse_ip_route, parse_openvpn_line, plan_routes


def net(text):
    return ipaddress.IPv4Network(text)


class ParseOpenVpnLineTests(unittest.TestCase):
    def test_linux_tap_device(self):
        line = "Wed Sep  3 10:00:01 2026 TUN/TAP device tap0 opened"
        self.assertEqual(parse_openvpn_line(line), ("ifname", "tap0"))

    def test_windows_named_adapter(self):
        line = "Wed Sep  3 10:00:01 2026 tap-windows6 device [Talk2m-eCatcher] opened"
        self.assertEqual(parse_openvpn_line(line), ("ifname", "Talk2m-eCatcher"))

    def test_vpn_address_from_the_push_reply(self):
        line = ("PUSH: Received control message: 'PUSH_REPLY,route-gateway 10.219.0.1,"
                "topology subnet,ping 10,comp-lzo no,ifconfig 10.219.12.44 255.255.0.0'")
        self.assertEqual(parse_openvpn_line(line), ("vpn_ip", "10.219.12.44"))

    def test_ready(self):
        line = "Wed Sep  3 10:00:09 2026 Initialization Sequence Completed"
        self.assertEqual(parse_openvpn_line(line), ("ready", ""))

    def test_uninteresting_lines_are_ignored(self):
        self.assertIsNone(parse_openvpn_line("Wed Sep  3 10:00:02 2026 UDP link local: (not bound)"))
        self.assertIsNone(parse_openvpn_line(""))


class ParseIpRouteTests(unittest.TestCase):
    OUTPUT = (
        "default via 192.168.1.1 dev wlan0 proto dhcp metric 600\n"
        "10.219.0.0/16 dev tap0 proto kernel scope link src 10.219.12.44\n"
        "169.254.0.0/16 dev wlan0 scope link metric 1000\n"
        "192.168.1.0/24 dev wlan0 proto kernel scope link src 192.168.1.23\n"
        "172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1 linkdown\n"
    )

    def test_extracts_the_networks(self):
        nets = parse_ip_route(self.OUTPUT)
        self.assertIn(net("192.168.1.0/24"), nets)
        self.assertIn(net("172.17.0.0/16"), nets)

    def test_default_route_is_dropped(self):
        # 0.0.0.0/0 overlaps everything; keeping it makes every LAN a conflict.
        self.assertNotIn(net("0.0.0.0/0"), parse_ip_route(self.OUTPUT))

    def test_link_local_is_dropped(self):
        self.assertNotIn(net("169.254.0.0/16"), parse_ip_route(self.OUTPUT))

    def test_survives_junk(self):
        self.assertEqual(parse_ip_route("nonsense\n\n"), [])


class PlanRoutesTests(unittest.TestCase):
    def test_no_overlap_routes_the_whole_subnet(self):
        plan = plan_routes(net("192.168.77.0/24"), "192.168.77.1", [net("192.168.1.0/24")])
        self.assertEqual(plan.mode, "subnet")
        self.assertEqual(plan.nets, [net("192.168.77.0/24")])
        self.assertIsNone(plan.conflict)

    def test_exact_overlap_falls_back_to_host_routes(self):
        plan = plan_routes(
            net("192.168.77.0/24"), "192.168.77.1", [net("192.168.77.0/24")],
            lan_device_ips=["192.168.77.10", "192.168.77.22"],
        )
        self.assertEqual(plan.mode, "hosts")
        self.assertEqual(plan.conflict, net("192.168.77.0/24"))
        self.assertEqual(
            plan.nets,
            [net("192.168.77.1/32"), net("192.168.77.10/32"), net("192.168.77.22/32")],
        )

    def test_a_local_supernet_also_conflicts(self):
        plan = plan_routes(net("192.168.77.0/24"), "192.168.77.1", [net("192.168.0.0/16")])
        self.assertEqual(plan.mode, "hosts")

    def test_host_routes_are_deduplicated_and_ordered(self):
        plan = plan_routes(
            net("192.168.77.0/24"), "192.168.77.1", [net("192.168.77.0/24")],
            lan_device_ips=["192.168.77.10", "192.168.77.1", "192.168.77.10"],
        )
        self.assertEqual(plan.nets, [net("192.168.77.1/32"), net("192.168.77.10/32")])

    def test_conflict_with_nothing_reachable_still_routes_the_ewon(self):
        plan = plan_routes(net("192.168.77.0/24"), "192.168.77.1", [net("192.168.77.0/24")])
        self.assertEqual(plan.nets, [net("192.168.77.1/32")])


if __name__ == "__main__":
    unittest.main()

import unittest

from talk2m.errors import Talk2MError
from talk2m.vpn import build_ovpn_config, pick_endpoint

UDP = {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 1194, "protocol": 0}
TCP = {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 443, "protocol": 1}
NAP = {"hostname": "client.vpn12.talk2m.com", "ip": "1.2.3.4", "port": 443, "protocol": 2}


class BuildConfigTests(unittest.TestCase):
    def test_layer_two_is_not_negotiable(self):
        # CLAUDE.md trap 5: the server pushes an L2 config, there is no tun fallback.
        self.assertIn("dev tap", build_ovpn_config(UDP))
        self.assertNotIn("dev tun", build_ovpn_config(UDP))

    def test_comp_lzo_is_always_present(self):
        # CLAUDE.md trap 6: dropping it is a silent framing mismatch, not an error.
        self.assertIn("comp-lzo", build_ovpn_config(UDP))

    def test_udp_endpoint(self):
        config = build_ovpn_config(UDP)
        self.assertIn("proto udp", config)
        self.assertIn("remote client.vpn12.talk2m.com 1194", config)

    def test_tcp_endpoint_uses_the_client_variant(self):
        self.assertIn("proto tcp-client", build_ovpn_config(TCP))

    def test_falls_back_to_the_ip_when_there_is_no_hostname(self):
        endpoint = dict(UDP, hostname=None)
        self.assertIn("remote 1.2.3.4 1194", build_ovpn_config(endpoint))

    def test_allow_compression_only_on_openvpn_25_and_up(self):
        self.assertIn("allow-compression yes", build_ovpn_config(UDP, allow_compression=True))
        self.assertNotIn("allow-compression", build_ovpn_config(UDP, allow_compression=False))

    def test_windows_tap_lines_are_opt_in(self):
        plain = build_ovpn_config(UDP)
        self.assertNotIn("dev-node", plain)
        self.assertNotIn("ip-win32", plain)
        windows = build_ovpn_config(UDP, windows_tap="Talk2m-eCatcher")
        self.assertIn('dev-node "Talk2m-eCatcher"', windows)
        self.assertIn("ip-win32 netsh", windows)

    def test_certificate_paths_stay_relative(self):
        # openvpn runs with cwd=workdir, which dodges backslash escaping on Windows.
        config = build_ovpn_config(UDP)
        self.assertIn("ca ca.crt", config)
        self.assertIn("cert client.crt", config)
        self.assertIn("key client.key", config)

    def test_server_certificate_is_verified(self):
        self.assertIn("remote-cert-tls server", build_ovpn_config(UDP))

    def test_no_blank_line_soup_when_options_are_off(self):
        config = build_ovpn_config(UDP)
        self.assertNotIn("\n\n", config)


class PickEndpointTests(unittest.TestCase):
    def test_prefers_udp_even_when_tcp_is_listed_first(self):
        chosen = pick_endpoint({"name": "vpn12", "EndPoints": [TCP, UDP]})
        self.assertEqual(chosen["protocol"], 0)

    def test_falls_back_to_tcp(self):
        chosen = pick_endpoint({"name": "vpn12", "EndPoints": [NAP, TCP]})
        self.assertEqual(chosen["protocol"], 1)

    def test_nap_only_is_refused_and_says_why(self):
        with self.assertRaises(Talk2MError) as caught:
            pick_endpoint({"name": "vpn12", "EndPoints": [NAP]})
        message = str(caught.exception)
        self.assertIn("vpn12", message)
        self.assertIn("stunnel", message)

    def test_no_endpoints_at_all(self):
        with self.assertRaises(Talk2MError):
            pick_endpoint({"name": "vpn12", "EndPoints": []})

    def test_explicit_preference_is_honoured(self):
        chosen = pick_endpoint({"name": "vpn12", "EndPoints": [TCP, UDP]}, prefer=(1, 0))
        self.assertEqual(chosen["protocol"], 1)


if __name__ == "__main__":
    unittest.main()

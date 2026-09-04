"""The tunnel: config generation, the openvpn process, and routes.

Everything above the process boundary is a pure function so it can be tested
without root, a tap device or a network.
"""

import ipaddress
import os
import re
import shutil
import subprocess
import time
from typing import List, NamedTuple, Optional

from .errors import Talk2MError
from .protocol import PROTO_NAMES, PROTO_TCP, PROTO_UDP

IS_WINDOWS = os.name == "nt"

# eCatcher's own TAP adapter and bundled binary, reused when OpenVPN isn't installed separately.
ECATCHER_OPENVPN = r"C:\Program Files (x86)\eCatcher-Talk2M\Talk2mVpnService\bin\openvpn.exe"
ECATCHER_TAP = "Talk2m-eCatcher"

# Paths are relative: openvpn runs with cwd=workdir, which avoids backslash
# escaping headaches in the config file on Windows.
OVPN_TEMPLATE = """\
client
dev tap
proto %(proto)s
float
remote %(host)s %(port)s
ca ca.crt
cert client.crt
key client.key
tls-version-min 1.2
data-ciphers AES-256-GCM:AES-128-GCM
resolv-retry infinite
nobind
%(options)s
persist-key
persist-tun
remote-cert-tls server
tls-exit
verb 3
mute 20
"""


def build_ovpn_config(endpoint, allow_compression=False, windows_tap=None):
    """The client config for one endpoint.

    comp-lzo stays whatever the server says: it pushes "comp-lzo no", which
    means framing present and compression off. Dropping the directive is a
    silent framing mismatch, not a clean error.
    """
    options = ["comp-lzo"]
    if allow_compression:  # OpenVPN >= 2.5 refuses comp-lzo without it
        options.append("allow-compression yes")
    if windows_tap:
        # Windows has no tun/tap by default: use eCatcher's adapter, and let
        # openvpn set the address with netsh (what Talk2mVpnService passes too).
        options.append('dev-node "%s"' % windows_tap)
        options.append("ip-win32 netsh")
    return OVPN_TEMPLATE % {
        "proto": "udp" if endpoint["protocol"] == PROTO_UDP else "tcp-client",
        "host": endpoint["hostname"] or endpoint["ip"],
        "port": endpoint["port"],
        "options": "\n".join(options),
    }


def pick_endpoint(endpoint_info, prefer=None):
    """eCatcher probes reachability first; we just prefer UDP, then TCP."""
    endpoints = endpoint_info.get("EndPoints") or []
    for want in (prefer or (PROTO_UDP, PROTO_TCP)):
        for endpoint in endpoints:
            if endpoint.get("protocol") == want:
                return endpoint
    raise Talk2MError(
        "no UDP/TCP endpoint on %s (only %s); the 443/NAP fallback needs stunnel, "
        "not implemented"
        % (endpoint_info.get("name"),
           [PROTO_NAMES.get(e.get("protocol")) for e in endpoints])
    )


def is_admin():
    if IS_WINDOWS:
        import ctypes
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.geteuid() == 0


def find_openvpn():
    found = shutil.which("openvpn")
    if found:
        return found
    candidates = ([ECATCHER_OPENVPN, r"C:\Program Files\OpenVPN\bin\openvpn.exe"]
                  if IS_WINDOWS else ["/usr/sbin/openvpn", "/usr/bin/openvpn"])
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    raise Talk2MError(
        "openvpn not found. Install it (apt install openvpn / choco install openvpn)"
        if not IS_WINDOWS else
        "openvpn.exe not found, and eCatcher's bundled copy is missing from %s"
        % ECATCHER_OPENVPN
    )


def openvpn_supports_allow_compression(binary):
    out = subprocess.run([binary, "--version"], capture_output=True, text=True).stdout
    match = re.search(r"OpenVPN (\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2))) >= (2, 5) if match else False


def write_session_files(workdir, cert, endpoint, binary):
    """Write ca/cert/key at 0600 and the config, all inside workdir."""
    for filename, pem in (("ca.crt", cert["ca"]),
                          ("client.crt", cert["cert"]),
                          ("client.key", cert["pvk"])):
        path = os.path.join(workdir, filename)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            fh.write(pem if pem.endswith("\n") else pem + "\n")
    config = build_ovpn_config(
        endpoint,
        allow_compression=openvpn_supports_allow_compression(binary),
        windows_tap=ECATCHER_TAP if IS_WINDOWS else None,
    )
    config_path = os.path.join(workdir, "catchfree.ovpn")
    with open(config_path, "w") as fh:
        fh.write(config)
    return config_path


# Linux: "TUN/TAP device tap0 opened" -- Windows: "tap-windows6 device [Talk2m-eCatcher] opened"
_IFNAME_BRACKET = re.compile(r"device \[([^\]]+)\] opened")
_IFNAME_PLAIN = re.compile(r"TUN/TAP device (\S+) opened")
# The address arrives inside the server's PUSH_REPLY: "...,ifconfig 10.219.12.44 255.255.0.0"
_VPN_IP = re.compile(r"ifconfig (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)")


def parse_openvpn_line(line):
    """One openvpn log line -> (what it told us, the value), or None.

    Kinds: "ifname", "vpn_ip", "ready".
    """
    if not line:
        return None
    match = _IFNAME_BRACKET.search(line) or _IFNAME_PLAIN.search(line)
    if match:
        return ("ifname", match.group(1))
    match = _VPN_IP.search(line)
    if match:
        return ("vpn_ip", match.group(1))
    if "Initialization Sequence Completed" in line:
        return ("ready", "")
    return None


class Tunnel:
    """A running openvpn process and what it told us about itself."""

    def __init__(self, proc):
        self.proc = proc
        self.ifname = None
        self.vpn_ip = None

    def read_line(self):
        return self.proc.stdout.readline()

    def poll(self):
        return self.proc.poll()

    def stop(self, timeout=10):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def start_openvpn(binary, workdir, on_line=None, timeout=60):
    """Start openvpn and wait for Initialization Sequence Completed.

    on_line receives every log line as it arrives, so callers can stream it
    without this function deciding where output belongs.
    """
    proc = subprocess.Popen(
        [binary, "--config", "catchfree.ovpn"], cwd=workdir,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    tunnel = Tunnel(proc)
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = tunnel.read_line()
        if not line:
            raise Talk2MError("openvpn exited during startup (rc=%s)" % proc.poll())
        line = line.rstrip()
        if on_line:
            on_line(line)
        parsed = parse_openvpn_line(line)
        if not parsed:
            continue
        kind, value = parsed
        if kind == "ifname":
            tunnel.ifname = value
        elif kind == "vpn_ip":
            tunnel.vpn_ip = value
        elif kind == "ready":
            return tunnel
    tunnel.stop()
    raise Talk2MError("openvpn did not come up within %ss" % timeout)


_IGNORED_LOCAL = (ipaddress.IPv4Network("0.0.0.0/0"),
                  ipaddress.IPv4Network("169.254.0.0/16"))


def parse_ip_route(output):
    """Networks from `ip route show`, minus the ones that overlap everything."""
    nets = []
    for line in output.splitlines():
        token = line.split()[0] if line.split() else ""
        if token == "default":
            continue
        try:
            candidate = ipaddress.IPv4Network(token, strict=False)
        except ValueError:
            continue
        if candidate in _IGNORED_LOCAL or candidate in nets:
            continue
        nets.append(candidate)
    return nets


def local_networks():
    """What this host is already on. Empty on Windows -- see phase 5."""
    if IS_WINDOWS:
        return []
    result = subprocess.run(["ip", "route", "show"], capture_output=True, text=True)
    return parse_ip_route(result.stdout) if result.returncode == 0 else []


class RoutePlan(NamedTuple):
    mode: str                     # "subnet" or "hosts"
    nets: List[ipaddress.IPv4Network]
    conflict: Optional[ipaddress.IPv4Network]


def plan_routes(lan_net, ewon_lan_ip, local_nets, lan_device_ips=()):
    """Decide what to add to the route table.

    If the Ewon's LAN overlaps a network this host is already on, routing the
    whole subnet would steal traffic from the user's own network. eCatcher
    falls back to host routes for the Ewon plus each known LAN device, and so
    do we (PROTOCOL.md section 3, step 7).
    """
    for local in local_nets:
        if lan_net.overlaps(local):
            hosts = []
            for address in [ewon_lan_ip] + list(lan_device_ips):
                if not address:
                    continue
                host = ipaddress.IPv4Network("%s/32" % address)
                if host not in hosts:
                    hosts.append(host)
            return RoutePlan("hosts", hosts, local)
    return RoutePlan("subnet", [lan_net], None)


def route(action, net, via, dev):
    """action is "add" or "del". net is an IPv4Network, via the Ewon's VPN ip."""
    if IS_WINDOWS:
        # route.exe resolves the interface from the gateway, which is on the TAP subnet.
        cmd = ["route", "add" if action == "add" else "delete",
               str(net.network_address), "mask", str(net.netmask), via]
        if action == "add":
            cmd += ["metric", "30"]
    else:
        cmd = ["ip", "route", action, str(net), "via", via, "dev", dev]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if action == "add" and result.returncode != 0:
        raise Talk2MError("route add failed: %s" % (result.stderr or result.stdout).strip())

"""The tunnel: config generation, the openvpn process, and routes.

Everything above the process boundary is a pure function so it can be tested
without root, a tap device or a network.
"""

import os
import re
import shutil
import subprocess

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
    config_path = os.path.join(workdir, "talk2m.ovpn")
    with open(config_path, "w") as fh:
        fh.write(config)
    return config_path

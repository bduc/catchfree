#!/usr/bin/env python3
"""
Minimal Linux client for Talk2M, reimplementing what eCatcher does.

Protocol notes: PROTOCOL.md (reverse-engineered from eCatcher 7.0.3 for interoperability).
Stdlib only. Needs `openvpn` and `ip` on PATH, and root (TAP device + routes).

    export TALK2M_ACCOUNT=acme TALK2M_USER=automation TALK2M_PASSWORD=...
    ./talk2m_connect.py list
    sudo -E ./talk2m_connect.py connect "MACHINE-042"

Ctrl-C (or SIGTERM) tears the tunnel down cleanly: disconnectDevice, closeUserTunnel, Session.stop.
"""

import argparse
import datetime
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import xmlrpc.client

IS_WINDOWS = os.name == "nt"

# The API host is hardcoded in eCatcher (Model.getServerName / Defaults.AS_HOSTNAME).
# NOT the <server_name> in ecatcherConfig.xml -- that is a legacy settings default, and
# as.pro.talk2m.com now serves a static stub that faults 1100 "no longer supported".
ACCOUNT_SERVER = os.environ.get("TALK2M_SERVER", "client.api.talk2m.com")
CLIENT_REVISION = os.environ.get("TALK2M_REVISION", "7.0.3")
# ClientInfo.uniqueID identifies the eCatcher *application* to Talk2M and is hardcoded
# in Model.login() -- it is not a per-installation value. Anything else earns fault 1001
# InvalidClient ("Client not found"). The <ClientUniqueId> in ecatcherConfig.xml is a
# different thing: it feeds clientIdentification, the remember-this-computer fingerprint
# (V1//savedClientId//MAC//user//volumeId, see Model.computeClientIdentification).
ECATCHER_CLIENT_ID = os.environ.get("TALK2M_CLIENT_ID", "4A356906-CE21-11DE-9CEA-618356D89593")

# URL module -> remote classes it serves. The two differ (Connections/index.php serves
# "Connection"), and Commons' three classes all live behind Session/index.php.
REMOTE_CLASSES = {
    "Session": ["Session", "Servers", "Informations"],
    "Accounts": ["Account", "ApplicationTokenService", "Contact", "Contract",
                 "FinancialTransaction", "M2U", "Security"],
    "Connections": ["Connection"],
    "Devices": ["Device", "DevicePool"],
    "Users": ["User", "UserGroup", "Role"],
    "DeviceManagement": ["Firmwares"],
}

PROTO_UDP, PROTO_TCP, PROTO_NAP = 0, 1, 2
PROTO_NAMES = {PROTO_UDP: "udp", PROTO_TCP: "tcp", PROTO_NAP: "nap(stunnel)"}
STATUS_ONLINE = 3


class Talk2MError(Exception):
    pass


# --------------------------------------------------------------------------- API


def make_ssl_context():
    """client.api.talk2m.com has an ordinary public certificate (DigiCert Global G2),
    so the system trust store is all we need. TALK2M_CA_BUNDLE covers sites behind a
    TLS-intercepting corporate proxy.

    (The legacy as.pro.talk2m.com host is on a private SHA-1 hierarchy ending at a 1998
    X.509 v1 VeriSign root, which OpenSSL 3.x rejects outright -- but that host is a
    decommissioned stub and nothing should talk to it.)
    """
    bundle = os.environ.get("TALK2M_CA_BUNDLE")
    return ssl.create_default_context(cafile=bundle) if bundle else ssl.create_default_context()


class _Transport(xmlrpc.client.SafeTransport):
    """SafeTransport that adds the headers eCatcher sends."""

    def __init__(self):
        super().__init__(context=make_ssl_context())

    def send_headers(self, connection, headers):
        super().send_headers(connection, headers)
        connection.putheader("eCatcher", CLIENT_REVISION)
        connection.putheader("Accept-Language", "en")
        connection.putheader("Format-Language", "en")


class Talk2M:
    def __init__(self, server=ACCOUNT_SERVER):
        self.server = server
        self.token = None
        self.user_id = None
        self.startup = None
        self._modules = {}

    def _module(self, url_module, remote_class):
        """Return a bound method namespace.

        The URL segment and the XML-RPC remote class are not the same thing:
        Connections/index.php exposes methods named "Connection.connectDevice".
        Attribute access on ServerProxy builds that dotted method name for us.
        """
        if url_module not in self._modules:
            url = "https://%s/clientServices/%s/index.php" % (self.server, url_module)
            self._modules[url_module] = xmlrpc.client.ServerProxy(
                url, transport=_Transport(), allow_none=True, use_builtin_types=True
            )
        return getattr(self._modules[url_module], remote_class)

    def _session(self):
        return self._module("Session", "Session")

    def _conn(self):
        return self._module("Connections", "Connection")

    def api(self, remote_class):
        """Any remote class, resolved to the URL module that serves it."""
        for url_module, classes in REMOTE_CLASSES.items():
            if remote_class in classes:
                return self._module(url_module, remote_class)
        raise Talk2MError("unknown remote class %r" % remote_class)

    @staticmethod
    def _call(fn, *args):
        try:
            return fn(*args)
        except xmlrpc.client.Fault as fault:
            # Apache XML-RPC puts the Java exception class in faultString.
            raise Talk2MError("%s (code %s)" % (fault.faultString, fault.faultCode)) from None

    # -- session

    def login(self, user, password, account, sms_code=None, send_sms=False):
        """eCatcher 7 always logs in through the two-step call, 2FA enabled or not.

        The plain Session.startAndGetInfo is legacy and not what the client uses.
        """
        info = self._call(
            self._session().startAndGetInfoWithSecondStep,
            {"username": user, "password": password, "accountName": account,
             "smsCode": sms_code or ""},
            {"uniqueID": ECATCHER_CLIENT_ID},
            {"sendSmsToPrimaryPhone": bool(send_sms),
             "rememberThisComputer": False,
             "isTwoStepAutorized": True},
        )
        two_step = info.get("twoStepAuthenticationInfo")
        if two_step:
            raise Talk2MError(self._describe_two_step(two_step, send_sms))
        self.startup = info
        self.token = info["token"]
        self.user_id = info["loggedUserInfo"]["id"]
        return info

    @staticmethod
    def _describe_two_step(two_step, send_sms):
        detail = []
        if two_step.get("isWrongTwoStepAuthenticationCode"):
            detail.append("the code was wrong")
        if two_step.get("remainingAttemptCount") is not None:
            detail.append("%s attempts left" % two_step["remainingAttemptCount"])
        phone = two_step.get("primaryPhoneNumberTail")
        if phone:
            detail.append("phone ending %s" % phone)
        return ("this account requires two-step authentication%s.\n"
                "       Re-run with --send-sms to have a code sent, then --sms-code <code>.\n"
                "       For unattended use, create a Talk2M user without 2FA."
                % (" (%s)" % ", ".join(detail) if detail else ""))

    def logout(self):
        if self.token:
            try:
                self._call(self._session().stop, self.token)
            finally:
                self.token = None

    # -- connections

    def certificate(self):
        return self._call(self._conn().getCertificate, self.token)

    def vpn_endpoints(self, device_id):
        return self._call(self._conn().getVpnServerEndPointInfo, self.token, device_id)

    def user_connection(self):
        return self._call(self._conn().getUserConnectionInfo, self.token, self.user_id)

    def connect_device(self, device_id):
        return self._call(self._conn().connectDevice, self.token, device_id)

    def disconnect_device(self, device_id):
        return self._call(self._conn().disconnectDevice, self.token, device_id)

    def close_user_tunnel(self):
        return self._call(self._conn().closeUserTunnel, self.token)

    # -- helpers

    def devices(self):
        return self.startup.get("deviceInfos") or []

    def find_device(self, name_or_id):
        for dev in self.devices():
            if str(dev["id"]) == str(name_or_id) or dev["name"] == name_or_id:
                return dev
        raise Talk2MError("no device named %r in account %s" % (name_or_id, self.startup["accountPublicInfo"].get("name")))


# ------------------------------------------------------------------------ OpenVPN


# Paths are relative: openvpn runs with cwd=workdir, which avoids backslash
# escaping headaches in the config file on Windows.
OVPN_TEMPLATE = """\
client
dev tap
proto {proto}
float
remote {host} {port}
ca ca.crt
cert client.crt
key client.key
tls-version-min 1.2
data-ciphers AES-256-GCM:AES-128-GCM
resolv-retry infinite
nobind
{compression}
persist-key
persist-tun
remote-cert-tls server
tls-exit
verb 3
mute 20
{platform_lines}
"""

# eCatcher's own TAP adapter and bundled binary, reused when OpenVPN isn't installed separately.
ECATCHER_OPENVPN = r"C:\Program Files (x86)\eCatcher-Talk2M\Talk2mVpnService\bin\openvpn.exe"
ECATCHER_TAP = "Talk2m-eCatcher"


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
    for candidate in ([ECATCHER_OPENVPN, r"C:\Program Files\OpenVPN\bin\openvpn.exe"] if IS_WINDOWS else
                      ["/usr/sbin/openvpn", "/usr/bin/openvpn"]):
        if os.path.exists(candidate):
            return candidate
    raise Talk2MError(
        "openvpn not found. Install it (apt install openvpn / choco install openvpn)"
        if not IS_WINDOWS else
        "openvpn.exe not found, and eCatcher's bundled copy is missing from %s" % ECATCHER_OPENVPN
    )


def openvpn_supports_allow_compression(binary):
    out = subprocess.run([binary, "--version"], capture_output=True, text=True).stdout
    m = re.search(r"OpenVPN (\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) >= (2, 5) if m else False


def pick_endpoint(endpoint_info):
    """eCatcher probes reachability first; we just prefer UDP, then TCP."""
    endpoints = endpoint_info.get("EndPoints") or []
    for want in (PROTO_UDP, PROTO_TCP):
        for ep in endpoints:
            if ep.get("protocol") == want:
                return ep
    raise Talk2MError(
        "no UDP/TCP endpoint on %s (only %s); the 443/NAP fallback needs stunnel, not implemented"
        % (endpoint_info.get("name"), [PROTO_NAMES.get(e.get("protocol")) for e in endpoints])
    )


def write_session_files(workdir, cert, endpoint, binary):
    for filename, pem in (("ca.crt", cert["ca"]), ("client.crt", cert["cert"]), ("client.key", cert["pvk"])):
        path = os.path.join(workdir, filename)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            fh.write(pem if pem.endswith("\n") else pem + "\n")
    # Server pushes "comp-lzo no", but the client must still agree on framing.
    compression = "comp-lzo\nallow-compression yes" if openvpn_supports_allow_compression(binary) else "comp-lzo"
    # Windows has no tun/tap by default: use eCatcher's adapter, and let openvpn
    # set the address with netsh (what Talk2mVpnService passes too).
    platform_lines = 'dev-node "%s"\nip-win32 netsh' % ECATCHER_TAP if IS_WINDOWS else ""
    config = OVPN_TEMPLATE.format(
        proto="udp" if endpoint["protocol"] == PROTO_UDP else "tcp-client",
        host=endpoint["hostname"] or endpoint["ip"],
        port=endpoint["port"],
        compression=compression,
        platform_lines=platform_lines,
    )
    config_path = os.path.join(workdir, "talk2m.ovpn")
    with open(config_path, "w") as fh:
        fh.write(config)
    return config_path


def start_openvpn(binary, workdir, timeout=60):
    """Start openvpn, wait for Initialization Sequence Completed, return (proc, ifname, vpn_ip)."""
    proc = subprocess.Popen(
        [binary, "--config", "talk2m.ovpn"], cwd=workdir,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    ifname = vpn_ip = None
    deadline = time.time() + timeout
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            raise Talk2MError("openvpn exited during startup (rc=%s)" % proc.poll())
        line = line.rstrip()
        print("  openvpn| " + line, file=sys.stderr)
        # Linux: "TUN/TAP device tap0 opened" -- Windows: "tap-windows6 device [Talk2m-eCatcher] opened"
        m = re.search(r"device \[([^\]]+)\] opened", line) or re.search(r"TUN/TAP device (\S+) opened", line)
        if m:
            ifname = m.group(1)
        m = re.search(r"ifconfig (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)", line)
        if m:
            vpn_ip = m.group(1)
        if "Initialization Sequence Completed" in line:
            return proc, ifname, vpn_ip
    proc.terminate()
    raise Talk2MError("openvpn did not come up within %ss" % timeout)


def route(action, net, via, dev):
    """action is "add" or "del". net is an IPv4Network, via the Ewon's VPN ip."""
    if IS_WINDOWS:
        # route.exe resolves the interface from the gateway, which is on the TAP subnet.
        cmd = ["route", "add" if action == "add" else "delete", str(net.network_address),
               "mask", str(net.netmask), via]
        if action == "add":
            cmd += ["metric", "30"]
    else:
        cmd = ["ip", "route", action, str(net), "via", via, "dev", dev]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if action == "add" and result.returncode != 0:
        raise Talk2MError("route add failed: %s" % (result.stderr or result.stdout).strip())


# ---------------------------------------------------------------------- commands


def cmd_list(api, _args):
    conn = {c["deviceId"]: c for c in (api.startup.get("DeviceConnectionInfos") or [])}
    print("%-6s %-28s %-16s %-18s %s" % ("id", "name", "vpn ip", "lan", "status"))
    for dev in sorted(api.devices(), key=lambda d: d["name"].lower()):
        info = conn.get(dev["id"], {})
        lan = "%s/%s" % (dev.get("lanIp") or "-", dev.get("subnetMask") or "-")
        status = {1: "disabled", 2: "offline", 3: "online", 4: "waking", 5: "approval"}.get(
            info.get("connectionStatus"), "?")
        print("%-6s %-28s %-16s %-18s %s" % (dev["id"], dev["name"], info.get("vpnIp") or "-", lan, status))


def _json_default(obj):
    if isinstance(obj, datetime.datetime):
        return obj.isoformat()
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", "replace")
    return str(obj)


def _collect(target, key, call, fn, *args):
    """Run one API call into target[key]; record the fault instead of aborting the dump.

    Plenty of these depend on the user's role (account admin vs plain user), so a
    partial dump with per-key _error entries is far more useful than one exception.
    """
    try:
        target[key] = call(fn, *args)
    except Exception as exc:
        target[key] = {"_error": str(exc)}


def cmd_dump(api, args):
    token, call, lang = api.token, api._call, args.language

    startup = dict(api.startup)
    # StartupInfo carries the OpenVPN client identity, private key included.
    if startup.get("userCertificate"):
        startup["userCertificate"] = {"_redacted": "contains the VPN private key (pvk)"}

    devices = startup.get("deviceInfos") or []
    device_ids = [d["id"] for d in devices]
    connections = {c["deviceId"]: c for c in (startup.get("DeviceConnectionInfos") or [])}
    for device in devices:
        device["connection"] = connections.get(device["id"])

    out = {
        "meta": {
            "generated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "server": api.server,
            "account": args.account,
            "user": args.user,
            "userId": api.user_id,
            "deviceCount": len(devices),
            "source": "eCatcher clientServices XML-RPC (reverse-engineered, see PROTOCOL.md)",
        },
        "session": startup,
        "devices": devices,
    }

    acct = out["accountDetail"] = {}
    _collect(acct, "info", call, api.api("Account").getInfo, token)
    _collect(acct, "publicInfo", call, api.api("Account").getPublicInfo, token)
    _collect(acct, "consumption", call, api.api("Account").getCurrentConsumption, token)
    _collect(acct, "contract", call, api.api("Contract").getCurrentInfo, token)
    _collect(acct, "contractDescription", call, api.api("Contract").getCurrentContractDescription, token)
    _collect(acct, "remainingCredit", call, api.api("FinancialTransaction").getRemainingCredit, token)
    _collect(acct, "currency", call, api.api("FinancialTransaction").getCurrency, token)
    _collect(acct, "currentMonthConsumption", call, api.api("FinancialTransaction").getCurrentMonthConsumption, token)
    _collect(acct, "passwordPolicy", call, api.api("Security").getPasswordPolicy, token)
    _collect(acct, "m2webHosts", call, api.api("M2U").getHostList, token)
    _collect(acct, "apiTokens", call, api.api("ApplicationTokenService").getApplicationTokens, token)
    _collect(acct, "contacts", call, api.api("Contact").getList, token)

    org = out["organisation"] = {}
    _collect(org, "groupIds", call, api.api("UserGroup").getList, token)
    if isinstance(org["groupIds"], list):
        _collect(org, "groups", call, api.api("UserGroup").getInfos, token, org["groupIds"])
        user_ids = sorted({uid for g in (org["groups"] if isinstance(org["groups"], list) else [])
                           for uid in (g.get("userList") or [])})
        org["userIds"] = user_ids
        if user_ids:
            _collect(org, "users", call, api.api("User").getInfos, token, user_ids)
    _collect(org, "roleIds", call, api.api("Role").getList, token)
    if isinstance(org["roleIds"], list):
        _collect(org, "roles", call, api.api("Role").getInfos, token, org["roleIds"])
    _collect(org, "poolIds", call, api.api("DevicePool").getList, token)
    if isinstance(org["poolIds"], list):
        _collect(org, "pools", call, api.api("DevicePool").getInfos, token, org["poolIds"])
    _collect(org, "editablePoolIds", call, api.api("DevicePool").getEditableList, token)
    _collect(org, "authorizedClients", call, api.api("User").getAuthorizedClients, token, api.user_id)

    fleet = out["fleet"] = {}
    if device_ids:
        _collect(fleet, "services", call, api.api("Device").getServiceInfos, token, device_ids)
        _collect(fleet, "lanDevices", call, api.api("Device").getLanDeviceInfos, token, device_ids)
        _collect(fleet, "inventory", call, api.api("Device").getInventoryInfos, token, device_ids)
        _collect(fleet, "firmware", call,
                 api.api("Firmwares").getDevicesFirmwareInformationAndFleetDescription, token, device_ids, lang)
        _collect(fleet, "firmwareUpgradeInfo", call,
                 api.api("Firmwares").getDevicesFirmwareUpgradeInformation, token, device_ids, lang)

    net = out["network"] = {}
    _collect(net, "vpnServersInAccount", call, api.api("Servers").getVpnServerListInAccount, token)
    _collect(net, "defaultVpnServer", call, api.api("Servers").getDefaultVpnServer, token)
    _collect(net, "vpnServerLocation", call, api.api("Servers").getVpnServerLocation, token)
    _collect(net, "vpnServerList", call, api.api("Servers").getVpnServerList)
    _collect(net, "myLocation", call, api.api("Servers").getMyLocation)
    _collect(net, "locations", call, api.api("Servers").getLocations, True)
    _collect(net, "connectionCheckerVersion", call, api.api("Servers").getConnectionCheckerVersion)
    _collect(net, "currentConnectionUsage", call, api.api("Connection").getCurrentConnectionUsage, token)
    _collect(net, "remainingConnections", call, api.api("Connection").getRemainingCurrentConnection, token)

    if args.full:
        # Per-device calls: one round trip each, so opt-in.
        for device in devices:
            extra = device["detail"] = {}
            _collect(extra, "vpnEndpoints", call, api.api("Connection").getVpnServerEndPointInfo, token, device["id"])
            _collect(extra, "applications", call, api.api("Device").getApplicationSupportedByTunnel, token, device["id"])
            _collect(extra, "tunnelMeasure", call, api.api("Device").getTunnelMesureResult, token, device["id"])
            if args.include_config:
                _collect(extra, "ewonConfiguration", call,
                         api.api("Device").retrieveEwonConfiguration, token, device["id"])

    text = json.dumps(out, indent=2, sort_keys=False, default=_json_default, ensure_ascii=False)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print("wrote %s (%.1f KB)" % (args.output, len(text) / 1024.0), file=sys.stderr)
    else:
        print(text)


def warn_if_adapter_busy():
    """On Windows there is one TAP adapter and eCatcher's service owns it while connected."""
    if not IS_WINDOWS:
        return
    out = subprocess.run(["tasklist", "/fi", "imagename eq openvpn.exe"],
                         capture_output=True, text=True).stdout.lower()
    if "openvpn.exe" in out:
        print("warning: openvpn.exe is already running (eCatcher connected?). The %s adapter can only\n"
              "         be held by one process -- disconnect eCatcher first, or expect an open_tun failure."
              % ECATCHER_TAP, file=sys.stderr)


def cmd_connect(api, args):
    warn_if_adapter_busy()
    device = api.find_device(args.device)
    device_id = device["id"]
    print("device %s (id %s, sn %s)" % (device["name"], device_id, device.get("sn")))

    endpoint_info = api.vpn_endpoints(device_id)
    endpoint = pick_endpoint(endpoint_info)
    print("vpn server %s -> %s:%s/%s" % (endpoint_info.get("name"), endpoint["hostname"],
                                         endpoint["port"], PROTO_NAMES[endpoint["protocol"]]))

    binary = find_openvpn()
    cert = api.startup.get("userCertificate") or api.certificate()
    workdir = tempfile.mkdtemp(prefix="talk2m-", dir="/run" if os.path.isdir("/run") else None)
    os.chmod(workdir, 0o700)

    proc = ifname = gateway = None
    routes = []
    connected_device = None
    try:
        write_session_files(workdir, cert, endpoint, binary)
        proc, ifname, vpn_ip = start_openvpn(binary, workdir)
        print("tunnel up: %s = %s" % (ifname, vpn_ip))

        # Wait until Talk2M itself considers our tunnel established.
        deadline = time.time() + 60
        while time.time() < deadline:
            if api.user_connection().get("connectionStatus") == STATUS_ONLINE:
                break
            time.sleep(0.25)
        else:
            raise Talk2MError("Talk2M never reported our user tunnel as online")

        info = api.connect_device(device_id)
        connected_device = device_id
        gateway = info["vpnIp"]
        print("device connected, vpn ip %s" % gateway)

        lan_ip, mask = device.get("lanIp"), device.get("subnetMask")
        if lan_ip and mask:
            net = ipaddress.IPv4Network("%s/%s" % (lan_ip, mask), strict=False)
            route("add", net, gateway, ifname)
            routes.append(net)
            print("routed %s via %s dev %s" % (net, gateway, ifname))
        else:
            print("no LAN subnet configured on the device; only %s is reachable" % gateway)

        print("\nconnected. Ctrl-C to disconnect.")
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        while proc.poll() is None:
            line = proc.stdout.readline()
            if line and args.verbose:
                print("  openvpn| " + line.rstrip(), file=sys.stderr)
        raise Talk2MError("openvpn exited (rc=%s)" % proc.returncode)
    except KeyboardInterrupt:
        print("\ndisconnecting...")
    finally:
        for net in routes:
            route("del", net, gateway, ifname)
        if connected_device:
            try:
                api.disconnect_device(connected_device)
                api.close_user_tunnel()
            except Talk2MError as exc:
                print("teardown warning: %s" % exc, file=sys.stderr)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        for name in ("ca.crt", "client.crt", "client.key", "talk2m.ovpn"):
            try:
                os.unlink(os.path.join(workdir, name))
            except OSError:
                pass
        os.rmdir(workdir)


DEFAULT_CREDENTIALS = os.path.join(os.path.expanduser("~"), ".talk2m.json")


def load_credentials(path):
    """Read {"account","user","password"} from a JSON file.

    Keeps the password out of shell history, argv (visible to other processes via ps
    or Task Manager) and any terminal transcript. Restrict the file: chmod 600, or on
    Windows `icacls %USERPROFILE%\\.talk2m.json /inheritance:r /grant:r %USERNAME%:R`.
    """
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not IS_WINDOWS and (os.stat(path).st_mode & 0o077):
        print("warning: %s is readable by other users; chmod 600 it" % path, file=sys.stderr)
    return {k: data.get(k) for k in ("account", "user", "password")}


def main():
    parser = argparse.ArgumentParser(description="Talk2M VPN client for Linux (unofficial)")
    parser.add_argument("--credentials", default=os.environ.get("TALK2M_CREDENTIALS", DEFAULT_CREDENTIALS),
                        help='JSON file with {"account","user","password"} (default %s)' % DEFAULT_CREDENTIALS)
    parser.add_argument("--account", default=os.environ.get("TALK2M_ACCOUNT"))
    parser.add_argument("--user", default=os.environ.get("TALK2M_USER"))
    parser.add_argument("--password", default=os.environ.get("TALK2M_PASSWORD"))
    parser.add_argument("--sms-code", help="2FA code, if the account enforces two-step login")
    parser.add_argument("--send-sms", action="store_true",
                        help="ask Talk2M to text a 2FA code to the primary phone")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--server", default=os.environ.get("TALK2M_SERVER"),
                        help="account server (default %s)" % ACCOUNT_SERVER)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list the fleet").set_defaults(func=cmd_list)
    dump = sub.add_parser("dump", help="dump everything the API exposes as JSON")
    dump.add_argument("-o", "--output", help="write to a file instead of stdout")
    dump.add_argument("--full", action="store_true",
                      help="add per-device calls (vpn endpoints, applications, tunnel measure)")
    dump.add_argument("--include-config", action="store_true",
                      help="with --full, also retrieve each Ewon's configuration (slow)")
    dump.add_argument("--language", default="en", help="language for firmware descriptions")
    dump.set_defaults(func=cmd_dump)
    connect = sub.add_parser("connect", help="open the tunnel to one device")
    connect.add_argument("device", help="device name or id")
    connect.set_defaults(func=cmd_connect)
    args = parser.parse_args()

    stored = load_credentials(args.credentials)
    for field in ("account", "user", "password"):
        if not getattr(args, field) and stored.get(field):
            setattr(args, field, stored[field])

    if not (args.account and args.user and args.password):
        parser.error("no credentials: set TALK2M_ACCOUNT/_USER/_PASSWORD, or write %s\n"
                     '       {"account": "...", "user": "...", "password": "..."}' % args.credentials)
    if args.cmd == "connect" and not is_admin():
        parser.error("connect needs %s (TAP device and routes)" %
                     ("an elevated shell (Run as Administrator)" if IS_WINDOWS else "root"))

    api = Talk2M(args.server or ACCOUNT_SERVER)
    try:
        api.login(args.user, args.password, args.account, args.sms_code, args.send_sms)
        # stderr, so `dump` can be piped as clean JSON
        print("logged in as user %s on account %s" % (api.user_id, args.account), file=sys.stderr)
        args.func(api, args)
    except (Talk2MError, ssl.SSLError, xmlrpc.client.ProtocolError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    finally:
        api.logout()
    return 0


if __name__ == "__main__":
    sys.exit(main())

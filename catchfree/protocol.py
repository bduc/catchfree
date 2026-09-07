import os
import ssl
import sys
import xmlrpc.client

from .errors import Talk2MError, describe_fault

# The API host is hardcoded in eCatcher (Model.getServerName / Defaults.AS_HOSTNAME).
# NOT the <server_name> in ecatcherConfig.xml -- that is a legacy settings default, and
# as.pro.talk2m.com now serves a static stub that faults 1100 "no longer supported".
ACCOUNT_SERVER = os.environ.get("CATCHFREE_SERVER", "client.api.talk2m.com")
CLIENT_REVISION = os.environ.get("CATCHFREE_REVISION", "7.0.3")
# ClientInfo.uniqueID identifies the eCatcher *application* to Talk2M and is hardcoded
# in Model.login() -- it is not a per-installation value. Anything else earns fault 1001
# InvalidClient ("Client not found"). The <ClientUniqueId> in ecatcherConfig.xml is a
# different thing: it feeds clientIdentification, the remember-this-computer fingerprint
# (V1//savedClientId//MAC//user//volumeId, see Model.computeClientIdentification).
ECATCHER_CLIENT_ID = os.environ.get("CATCHFREE_CLIENT_ID", "4A356906-CE21-11DE-9CEA-618356D89593")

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

# A hung Talk2M must not wedge a teardown that systemd is waiting on.
_RPC_TIMEOUT_RAW = os.environ.get("CATCHFREE_RPC_TIMEOUT", "30")
try:
    RPC_TIMEOUT = float(_RPC_TIMEOUT_RAW)
except ValueError:
    # Parsed at import time, so a malformed value must not take every command
    # down with a ValueError traceback before main() gets a chance to run.
    print("warning: CATCHFREE_RPC_TIMEOUT=%r is not a number; using the default 30s"
          % _RPC_TIMEOUT_RAW, file=sys.stderr)
    RPC_TIMEOUT = 30.0

# Session.stop faults on a token that is already gone; that is not worth reporting.
EXPECTED_LOGOUT_FAULTS = ("InvalidToken", "SessionExpired")


# --------------------------------------------------------------------------- API


def make_ssl_context():
    """client.api.talk2m.com has an ordinary public certificate (DigiCert Global G2),
    so the system trust store is all we need. CATCHFREE_CA_BUNDLE covers sites behind a
    TLS-intercepting corporate proxy.

    (The legacy as.pro.talk2m.com host is on a private SHA-1 hierarchy ending at a 1998
    X.509 v1 VeriSign root, which OpenSSL 3.x rejects outright -- but that host is a
    decommissioned stub and nothing should talk to it.)
    """
    bundle = os.environ.get("CATCHFREE_CA_BUNDLE")
    return ssl.create_default_context(cafile=bundle) if bundle else ssl.create_default_context()


class _Transport(xmlrpc.client.SafeTransport):
    """SafeTransport that adds the headers eCatcher sends."""

    def __init__(self):
        super().__init__(context=make_ssl_context())

    def make_connection(self, host):
        connection = super().make_connection(host)
        connection.timeout = RPC_TIMEOUT
        return connection

    def send_headers(self, connection, headers):
        super().send_headers(connection, headers)
        connection.putheader("eCatcher", CLIENT_REVISION)
        connection.putheader("Accept-Language", "en")
        connection.putheader("Format-Language", "en")


def _default_proxy(url):
    return xmlrpc.client.ServerProxy(
        url, transport=_Transport(), allow_none=True, use_builtin_types=True
    )


class Talk2M:
    def __init__(self, server=ACCOUNT_SERVER, proxy_factory=None):
        self.server = server
        self.token = None
        self.user_id = None
        self.startup = None
        self._modules = {}
        self._proxy_factory = proxy_factory or _default_proxy

    def _module(self, url_module, remote_class):
        """Return a bound method namespace.

        The URL segment and the XML-RPC remote class are not the same thing:
        Connections/index.php exposes methods named "Connection.connectDevice".
        Attribute access on ServerProxy builds that dotted method name for us.
        """
        if url_module not in self._modules:
            url = "https://%s/clientServices/%s/index.php" % (self.server, url_module)
            self._modules[url_module] = self._proxy_factory(url)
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
            info = describe_fault(fault.faultCode, fault.faultString)
            raise Talk2MError(info.message, fault=info) from None

    # -- session

    def login(self, user, password, account, sms_code=None, send_sms=False):
        """eCatcher 7 always logs in through the two-step call, 2FA enabled or not.

        The plain Session.startAndGetInfo is legacy and not what the client uses.

        Returns the StartupInfo. When the account demands a second factor the
        response carries twoStepAuthenticationInfo, no token is set, and it is
        the caller's job to collect a code and call again -- the protocol layer
        does not decide how to ask.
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
        if info.get("twoStepAuthenticationInfo"):
            return info
        self.startup = info
        self.token = info["token"]
        self.user_id = info["loggedUserInfo"]["id"]
        return info

    def logout(self):
        if self.token:
            try:
                self._call(self._session().stop, self.token)
            except Exception as exc:
                # A dead token is the expected case -- Session.stop faults on a
                # stale one, and logout runs from a finally: where raising would
                # turn a command that already succeeded into a traceback. Widened
                # past Talk2MError because _call only wraps xmlrpc.client.Fault:
                # an OSError or ssl.SSLError from a broken transport arrives here
                # raw, and logout is the one thing that runs on every exit path.
                # Anything other than a dead token means Talk2M refused for a
                # reason worth seeing.
                fault = getattr(exc, "fault", None)
                if not (fault and fault.name in EXPECTED_LOGOUT_FAULTS):
                    print("warning: logout failed: %s" % exc, file=sys.stderr)
            finally:
                self.token = None

    # -- connections

    def certificate(self):
        return self._call(self._conn().getCertificate, self.token)

    def vpn_endpoints(self, device_id):
        return self._call(self._conn().getVpnServerEndPointInfo, self.token, device_id)

    def user_connection(self):
        return self._call(self._conn().getUserConnectionInfo, self.token, self.user_id)

    def device_connection_infos(self, device_ids):
        """Connection.getDeviceConnectionInfos -- one batched round trip for the
        live half of every device this session can see: connectionStatus, vpnIp,
        connectedUserIds, lastStatusDate (Commons/types/DeviceConnectionInfo.java).

        This is what `startup["DeviceConnectionInfos"]` holds right after login
        (StartupInfo carries one snapshot of it -- see login()) and what goes
        stale the instant anyone on the account opens or closes a tunnel,
        because nothing re-fetches it afterwards. The batched form, not the
        single-device getDeviceConnectionInfo: eCatcher's own Ewon.java
        (getConnectionDatas) asks for the whole id list in one call, the same
        shape dump.py's other fleet-wide calls already use (a plain list of ids,
        not a ListType wrapper -- xmlrpc.client encodes a Python list as the
        wire's <array> either way).
        """
        return self._call(self._conn().getDeviceConnectionInfos, self.token, list(device_ids))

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

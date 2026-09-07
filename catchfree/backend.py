"""The seam every front-end programs against.

Three implementations: DirectBackend does the work in this process (and needs
root to connect), ServiceBackend will talk to the daemon over a socket in
phase 2, FakeBackend answers from canned data so the GUI can be built without
touching production Talk2M.
"""

import abc
import collections
import datetime
import threading
import time
from typing import List, NamedTuple, Optional

from . import dump as dump_module
from . import stats as stats_module
from .errors import Fault, Talk2MError
from .protocol import Talk2M
from .session import ConnectSession, Event, State, STEPS

STATUS_NAMES = {1: "disabled", 2: "offline", 3: "online", 4: "waking", 5: "approval"}
LOG_LIMIT = 500


class LoginResult(NamedTuple):
    status: str                    # "ok" or "two_step_required"
    fleet: List[dict]
    two_step: Optional[dict] = None
    user_id: Optional[int] = None


def _last_seen(value):
    """DeviceConnectionInfo.lastStatusDate -> an ISO-8601 string, or None.

    protocol.py's ServerProxy is built with use_builtin_types=True, so a
    dateTime.iso8601 on the wire arrives here as a real datetime.datetime --
    and that must not escape a fleet row: rows cross a socket and an HTTP
    boundary and get JSON-encoded on the way, where a naive datetime is a
    serialisation failure (or, worse, a silent inconsistency between
    DirectBackend and ServiceBackend) waiting to happen. A string (already
    ISO, e.g. one that has already round-tripped through the daemon once)
    passes through unchanged. Anything else -- absent, or a shape Talk2M has
    never actually been observed to send, since this has not yet been
    checked against a live account -- becomes None rather than raising: an
    upstream surprise here must degrade to "unknown", not take the whole
    fleet listing down with it.
    """
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return None


def _connected_users(info):
    """DeviceConnectionInfo.connectedUserIds -> a list of user ids, never None.

    Kept raw on purpose: this layer does not know which id (if any) is the
    session's own user, so it cannot decide "someone else has this open" --
    that belongs to whichever front-end is showing the row. Anything that is
    not actually a list (absent, or a shape Talk2M has never been observed to
    send) becomes [], the same "no news" value as an empty list, rather than
    raising.
    """
    users = info.get("connectedUserIds")
    return list(users) if isinstance(users, (list, tuple)) else []


def _unknown_firmware_status():
    """The `firmwareStatus` a row gets when nothing is known about it -- a
    device the firmware calls never mentioned, or a total fetch failure (see
    _fetch_firmware).

    None in every slot, deliberately: `securityUpgradeAvailable: False` here
    would read as "checked, and no, this device is fine", a claim this
    function is in no position to make. Only a real answer from Talk2M earns
    a `True` or a `False`; "we do not know" gets `None`, the same convention
    `lastSeen`/`_last_seen` already uses for "Talk2M did not say".
    """
    return {"status": None, "statusText": None, "securityUpgradeAvailable": None}


def _firmware_fields(firmware_map, device_id):
    """(firmware name, firmwareStatus) for one device out of a map _fetch_firmware built.

    `firmware_map` is None (no fetch attempted -- see DirectBackend._ensure_firmware,
    called lazily), or {} / missing this device (the fetch ran but failed, or Talk2M's
    answer simply never mentioned this id) -- all three collapse to the same "unknown"
    pair here, because a caller cannot tell them apart and should not need to.
    """
    entry = (firmware_map or {}).get(device_id)
    if not isinstance(entry, dict):
        return None, _unknown_firmware_status()
    status = entry.get("firmwareStatus")
    if not isinstance(status, dict):
        status = _unknown_firmware_status()
    return entry.get("firmware"), status


def _fetch_firmware(api, device_ids, language="en"):
    """Best-effort per-device firmware info, keyed by device id -> {"firmware", "firmwareStatus"}.

    Two Firmwares round trips, the same two calls eCatcher itself makes before it can
    show a firmware column (src/ecatcher's Ewon.getDeviceFirmwareInfo, then
    fetchFirmwaresInfos): getDevicesFirmwareInformationAndFleetDescription for the
    per-device status and current version id, then getFirmwaresInformation to resolve
    that version id to the human-readable name eCatcher's own fleet view shows.

    `currentFirwareVersionId` -- HMS's own typo, in DeviceFirmwareInfo.java -- is the
    key actually on the wire; the correctly-spelled version does not exist and reading
    it would just always return None.

    Both calls are role-gated like everything else this account might not be admin
    for (see dump.py's own `_collect`), and unlike dump.py there is no per-key fault
    slot to fall back into here: this function has exactly one job, handing
    fleet_rows() a firmware map, so on ANY failure of the first call -- a fault, a
    timeout, a shape Talk2M has never been observed to send -- the whole map degrades
    to {}. A failure of only the second call (the name lookup) is narrower and is
    handled on its own: every device still gets its real status/statusText/security
    flag from the first call, just `firmware: None` instead of a version string.
    Either way this never raises -- fleet_rows() renders an unknown device exactly as
    it would one this call never heard of, and a failure to read firmware must never
    stop someone opening a tunnel.

    Never calls Firmwares.upgradeFirmware, and nothing here should ever grow a call
    that does -- see CLAUDE.md and this project's read-only rule for every getter that
    is not one of the two named above.
    """
    if not device_ids:
        return {}
    try:
        info = api._call(api.api("Firmwares").getDevicesFirmwareInformationAndFleetDescription,
                         api.token, list(device_ids), language)
        entries = (info or {}).get("deviceFirmwareInfoList") or []
        by_device = {}
        version_ids = set()
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("deviceId") is None:
                continue
            by_device[entry["deviceId"]] = entry
            version_id = entry.get("currentFirwareVersionId")  # sic -- see docstring
            if version_id is not None:
                version_ids.add(version_id)
        names = {}
        if version_ids:
            try:
                firmwares = api._call(api.api("Firmwares").getFirmwaresInformation,
                                      api.token, list(version_ids), language)
            except Exception:
                # The name lookup is a nice-to-have on top of status/statusText, which
                # already came back fine above -- a device still gets a real status
                # and a real security flag, just no version string to show.
                firmwares = []
            for fw in firmwares or []:
                if isinstance(fw, dict) and fw.get("firmwareId") is not None:
                    names[fw["firmwareId"]] = fw.get("name")
        result = {}
        for device_id, entry in by_device.items():
            version_id = entry.get("currentFirwareVersionId")
            result[device_id] = {
                "firmware": names.get(version_id) if version_id is not None else None,
                "firmwareStatus": {
                    "status": entry.get("status"),
                    "statusText": entry.get("statusText"),
                    "securityUpgradeAvailable": bool(entry.get("securityUpgradeVersion")),
                },
            }
        return result
    except Exception:
        return {}


def fleet_rows(startup, firmware_map=None):
    """StartupInfo (+ an optional firmware map from _fetch_firmware) -> the fleet
    as both front-ends want to show it.

    `firmware_map` is None for any caller that has not fetched firmware at all --
    every existing caller before this field existed, and fleet_rows() itself when
    called with just one argument (service.py's _expected_fleet_keys, in particular,
    relies on this to still produce the full, current key set from a synthetic
    StartupInfo with no firmware fetch behind it at all).
    """
    connections = {c["deviceId"]: c
                   for c in (startup.get("DeviceConnectionInfos") or [])}
    rows = []
    for device in startup.get("deviceInfos") or []:
        info = connections.get(device["id"], {})
        firmware, firmware_status = _firmware_fields(firmware_map, device["id"])
        rows.append({
            "id": device["id"],
            "name": device["name"],
            "sn": device.get("sn"),
            "description": device.get("description"),
            "lanIp": device.get("lanIp"),
            "subnetMask": device.get("subnetMask"),
            "vpnIp": info.get("vpnIp"),
            "status": STATUS_NAMES.get(info.get("connectionStatus"), "unknown"),
            "lastSeen": _last_seen(info.get("lastStatusDate")),
            "connectedUsers": _connected_users(info),
            "firmware": firmware,
            "firmwareStatus": firmware_status,
        })
    return sorted(rows, key=lambda row: row["name"].lower())


def idle_status():
    """The status every backend reports when nothing is connected.

    One schema, always the same keys, so a front-end never has to ask which
    backend it is holding or how far through login it got. Matches
    ConnectSession.status().
    """
    return {
        "state": State.IDLE,
        "device": None,
        "gateway": None,
        "ifname": None,
        "vpnIp": None,
        "routes": [],
        "routeMode": "none",
        "conflict": None,
        "since": None,
    }


class Backend(abc.ABC):
    # True when a tunnel this backend opens is held in this process, and so is
    # gone the moment this process exits -- governs whether `connect` must
    # block until told to stop, or can simply return once the tunnel is up.
    owns_tunnel = True

    @abc.abstractmethod
    def login(self, account, user, password, sms_code=None, send_sms=False):
        """-> LoginResult."""

    @abc.abstractmethod
    def fleet(self):
        """-> list of fleet rows."""

    @abc.abstractmethod
    def connect(self, device_id):
        """-> status dict."""

    @abc.abstractmethod
    def disconnect(self):
        """Tear the tunnel down. Idempotent."""

    @abc.abstractmethod
    def status(self):
        """-> status dict."""

    @abc.abstractmethod
    def stats(self):
        """-> connection statistics dict. Same keys in every state."""

    @abc.abstractmethod
    def logs(self, limit=200):
        """-> recent Events, oldest first."""

    @abc.abstractmethod
    def subscribe(self, callback):
        """Call callback(Event) for every event from now on."""

    @abc.abstractmethod
    def dump(self, **kwargs):
        """-> the full API dump as a dict."""

    @abc.abstractmethod
    def logout(self):
        """Disconnect if connected, then end the Talk2M session."""

    @abc.abstractmethod
    def release(self):
        """Release this client's use of the backend, without necessarily ending the session.

        For a backend that lives only in this process, that is the same thing as
        logout() -- there is nobody else who could keep using the session once this
        process lets go of it. For a backend fronting a shared daemon, it is not:
        the session, and any tunnel it holds, belongs to the daemon and outlives
        this call. Every command must call this on its way out; only the explicit
        `logout` subcommand should call logout() through here.
        """


class DirectBackend(Backend):
    """Everything in this process. Needs root to connect."""

    owns_tunnel = True  # holds the openvpn child itself

    def __init__(self, server=None, api_factory=None, session_factory=None):
        factory = api_factory or (lambda srv: Talk2M(srv) if srv else Talk2M())
        self._api = factory(server)
        self._session_factory = session_factory or ConnectSession
        self._session = None
        self._subscribers = []
        self._log = collections.deque(maxlen=LOG_LIMIT)
        self._account = None
        self._user = None
        # None = not fetched for this session yet; a dict (possibly {}, on total
        # failure -- see _fetch_firmware) once it has been. Populated lazily, by
        # whichever of login() or fleet() needs it first, and reused for the rest
        # of the session -- see _ensure_firmware's own docstring for why.
        self._firmware = None
        self._sampler = stats_module.Sampler()
        # The daemon shares one DirectBackend across every client thread, and
        # Sampler.sample() mutates its baseline (self._last) without any
        # locking of its own. Guards only the sampler call itself -- never
        # probe_rtt, which shells out to `ping` and can block for up to a
        # second; holding a lock across that would serialize every stats()
        # caller behind one subprocess, the same invariant already hard-won
        # elsewhere in this codebase (never hold a lock across a blocking
        # backend call).
        self._sampler_lock = threading.Lock()

    # -- events

    def _emit(self, event):
        self._log.append(event)
        for callback in list(self._subscribers):
            callback(event)

    def subscribe(self, callback):
        self._subscribers.append(callback)

    def logs(self, limit=200):
        return list(self._log)[-limit:]

    # -- session

    def login(self, account, user, password, sms_code=None, send_sms=False):
        if self._session is not None and self._session.status()["state"] != State.IDLE:
            if (account, user) == (self._account, self._user):
                # Re-attach. Replacing the session would orphan the tunnel it holds:
                # openvpn still running, routes still installed, and Talk2M never
                # told to disconnect the device.
                return LoginResult("ok", fleet_rows(self._api.startup, self._ensure_firmware()),
                                   None, self._api.user_id)
            raise Talk2MError(
                "a tunnel is already up as %s" % self._user,
                fault=Fault(None, "SessionBusy", "a tunnel is already up as %s" % self._user,
                            "disconnect it before logging in as someone else", ""))
        if self._api.token:
            # Reachable when the tunnel went idle on its own -- openvpn exited, or a
            # plain disconnect() -- while the Talk2M session token was still live.
            # Logging in again would just overwrite self._api.token, leaking the old
            # one against the account's session quota instead of closing it first.
            self._api.logout()
        # A fresh login invalidates any firmware this backend cached for whoever
        # was logged in before -- reachable above (the "went idle on its own"
        # branch just above logs a *different* account back in without ever
        # going through logout(), which is the usual place this gets cleared).
        self._firmware = None
        info = self._api.login(user, password, account, sms_code=sms_code, send_sms=send_sms)
        two_step = info.get("twoStepAuthenticationInfo")
        if two_step:
            return LoginResult("two_step_required", [], two_step)
        self._account, self._user = account, user
        self._session = self._session_factory(self._api, on_event=self._emit)
        return LoginResult("ok", fleet_rows(info, self._ensure_firmware()), user_id=self._api.user_id)

    def _require_session(self):
        if self._session is None:
            raise Talk2MError("not logged in")
        return self._session

    def _ensure_firmware(self):
        """This session's firmware map, fetching it once if nobody has yet.

        Firmware barely changes and both calls behind it (see _fetch_firmware)
        are fleet-wide, so fetching again on every fleet() would double this
        backend's round trips to Talk2M for something that almost never has
        anything new to say. Cached for the life of the session; login() and
        logout() are what reset self._firmware to None again, not this method.
        """
        if self._firmware is None:
            device_ids = [d["id"] for d in (self._api.startup or {}).get("deviceInfos") or []]
            self._firmware = _fetch_firmware(self._api, device_ids)
        return self._firmware

    def fleet(self):
        self._require_session()
        return fleet_rows(self._api.startup, self._ensure_firmware())

    def connect(self, device_id):
        return self._require_session().connect(device_id)

    def disconnect(self):
        if self._session is not None:
            self._session.disconnect()

    def status(self):
        return self._session.status() if self._session is not None else idle_status()

    def stats(self):
        status = self.status()
        if status["state"] != State.CONNECTED:
            with self._sampler_lock:
                self._sampler.reset()
            return stats_module.idle_stats()
        with self._sampler_lock:
            sample = self._sampler.sample(status["ifname"])
        if sample["ifname"] is not None:
            sample["rtt"], sample["loss"] = stats_module.probe_rtt(status["gateway"])
        return sample

    def dump(self, **kwargs):
        self._require_session()
        return dump_module.collect(self._api, account=self._account, user=self._user, **kwargs)

    def logout(self):
        self.disconnect()
        self._api.logout()
        self._session = None
        # Invalidated, not carried into whatever session comes next -- a fresh
        # login() re-fetches rather than handing a new (possibly different)
        # account a stranger's firmware map.
        self._firmware = None

    def release(self):
        # This session belongs to this process; nobody else could use it once we
        # let go, so abandoning the token instead of logging out would just leak
        # it against the account's session quota.
        self.logout()


FAKE_DEVICES = [
    # lastSeenAge is in seconds, relative to __init__'s clock reading (self._clock),
    # not baked into a fixed timestamp -- so the demo stays believable ("3m", "6d",
    # ...) no matter when this runs, the same reason FakeBackend.stats() computes
    # its traffic numbers off elapsed time rather than a canned constant. It is
    # resolved to an ISO string once, at construction, and held fixed after that --
    # a real backend's lastSeen is only as fresh as the last login's StartupInfo
    # snapshot, so two fleet() calls a moment apart must agree exactly.
    # connectedUsers is left non-empty on one device so the "someone else has this
    # open" case has something to render.
    #
    # firmware/firmwareStatus mirror what _fetch_firmware would hand fleet_rows()
    # after a real pair of Firmwares calls -- status is DeviceFirmwareStatus's own
    # numbering (Commons/types/DeviceFirmwareStatus.java: 1 up to date, 2 security
    # issues, 3 not supported, 4 unknown), and statusText is written the way HMS's
    # own wording reads, not invented here. PUMP-7 is the one canned device with a
    # security upgrade pending, so that path renders in the CLI and the GUI without
    # touching a real account; OVEN-12 is the one with firmware left at None -- the
    # "the calls ran but never mentioned this device" case _firmware_fields()
    # collapses to the same unknown status as a total fetch failure.
    {"id": 1, "name": "MACHINE-042", "sn": "1904-0031", "description": "Filling line 1",
     "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": 180, "connectedUsers": [],
     "firmware": "13.2s0", "firmwareStatus": {"status": 1, "statusText": "Up to date",
                                              "securityUpgradeAvailable": False}},
    {"id": 2, "name": "PUMP-7", "sn": "1904-0032", "description": "Transfer pump",
     "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0", "online": False,
     "lastSeenAge": 6 * 86400, "connectedUsers": [58204],
     "firmware": "10.2s0", "firmwareStatus": {"status": 2, "statusText": "Security update available",
                                              "securityUpgradeAvailable": True}},
    {"id": 3, "name": "LINE-3", "sn": "1811-0007", "description": "Packaging",
     "lanIp": "192.168.3.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": 45, "connectedUsers": [],
     "firmware": "13.2s0", "firmwareStatus": {"status": 1, "statusText": "Up to date",
                                              "securityUpgradeAvailable": False}},
    {"id": 4, "name": "OVEN-12", "sn": "2001-0114", "description": "Curing oven",
     "lanIp": "192.168.12.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": 4 * 3600, "connectedUsers": [],
     "firmware": None, "firmwareStatus": {"status": None, "statusText": None,
                                          "securityUpgradeAvailable": None}},
    # Deliberately on a network a laptop is likely to be on, so the host-route
    # fallback has something to trigger on in the GUI. lastSeenAge is None --
    # Talk2M does not guarantee lastStatusDate is populated for every device,
    # and a fake that always filled it in would let that assumption go
    # unchecked until a real account disagreed.
    {"id": 5, "name": "DRYER-2", "sn": "2001-0115", "description": "Dryer, on a colliding LAN",
     "lanIp": "192.168.1.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": None, "connectedUsers": [],
     "firmware": "9.1", "firmwareStatus": {"status": 3, "statusText": "Firmware update not supported",
                                           "securityUpgradeAvailable": False}},
]

_FAKE_STEP_MESSAGES = {
    "endpoint": ("Choosing a VPN endpoint", "client.vpn12.talk2m.com:1194/udp"),
    "tunnel": ("Bringing the tunnel up", "tap0 = 10.219.12.44"),
    "registered": ("Waiting for Talk2M to see the tunnel", "Talk2M sees the tunnel"),
    "device": ("Connecting the device", "the device is at 10.219.12.30"),
    "route": ("Routing the machine LAN", "routed"),
}

_FAKE_FAILURES = {
    "endpoint": "no UDP/TCP endpoint on vpn12; the 443/NAP fallback needs stunnel",
    "tunnel": "openvpn exited during startup (rc=1)",
    "registered": "Talk2M never reported our user tunnel as online",
    "device": "The Ewon is offline.",
    "route": "route add failed: RTNETLINK answers: File exists",
}


class FakeBackend(Backend):
    """Canned data and a simulated tunnel.

    Exists so the GUI can be built, demoed and screenshotted without a Talk2M
    account -- and so failure states can be looked at on demand instead of
    waiting for production to produce one.
    """

    owns_tunnel = True  # simulates one in this process

    def __init__(self, delay=0.0, fail_at=None, devices=None, clock=time.time):
        self._delay = delay
        self._fail_at = fail_at
        self._devices = [dict(device) for device in (devices or FAKE_DEVICES)]
        # Baked in once, against the clock at construction time, rather than
        # recomputed on every fleet() call: a real backend's lastSeen is only
        # as fresh as the StartupInfo snapshot from the last login, so it does
        # not drift between two fleet() calls a moment apart either. Baking it
        # per-call instead produced a fresh microsecond-precision string every
        # time and broke bridge.py's snapshot(), which compares two fleet()
        # calls for equality.
        now = clock()
        for device in self._devices:
            age = device.get("lastSeenAge")
            device["lastSeen"] = (
                None if age is None
                else datetime.datetime.fromtimestamp(
                    now - age, tz=datetime.timezone.utc).isoformat())
        self._subscribers = []
        self._log = collections.deque(maxlen=LOG_LIMIT)
        self._logged_in = False
        self._sms_sent = False
        self._connected = None
        self._status = idle_status()
        self._account = None
        self._user = None
        self._clock = clock
        self._stats_base = None
        # Mirrors stats.Sampler's real contract: the first sample after a
        # connect has totals but no rate, because there is no baseline to
        # difference against yet. Tracked separately from _stats_base (which
        # only says "a connection is in progress") so a GUI built and tested
        # only against fake mode is still forced to handle the None case
        # before it ever touches a real tunnel.
        self._stats_sampled = False

    # -- events

    def _emit(self, event):
        self._log.append(event)
        for callback in list(self._subscribers):
            callback(event)

    def subscribe(self, callback):
        self._subscribers.append(callback)

    def logs(self, limit=200):
        return list(self._log)[-limit:]

    # -- session

    def login(self, account, user, password, sms_code=None, send_sms=False):
        if self._logged_in and self._status["state"] != State.IDLE:
            if (account, user) == (self._account, self._user):
                # Re-attach, mirroring DirectBackend: replacing what we're
                # holding would orphan the simulated tunnel.
                return LoginResult("ok", self.fleet(), user_id=77)
            raise Talk2MError(
                "a tunnel is already up as %s" % self._user,
                fault=Fault(None, "SessionBusy", "a tunnel is already up as %s" % self._user,
                            "disconnect it before logging in as someone else", ""))
        if self._fail_at == "login" and not sms_code and not self._sms_sent:
            self._sms_sent = True
            return LoginResult("two_step_required", [], {
                "primaryPhoneNumberTail": "42",
                "remainingAttemptCount": 3,
                "isWrongTwoStepAuthenticationCode": False,
            })
        self._logged_in = True
        self._account, self._user = account, user
        return LoginResult("ok", self.fleet(), user_id=77)

    def _require_login(self):
        if not self._logged_in:
            raise Talk2MError("not logged in")

    def fleet(self):
        # Matches DirectBackend.fleet()'s own _require_session() call --
        # bridge.py's snapshot() probes exactly this ("does fleet() raise")
        # to discover a session it did not itself start, and a fake that
        # answered regardless of login would make that probe report "logged
        # in" for a FakeBackend nobody ever logged in to.
        self._require_login()
        rows = []
        for device in self._devices:
            connected = self._connected == device["id"]
            rows.append({
                "id": device["id"],
                "name": device["name"],
                "sn": device["sn"],
                "description": device["description"],
                "lanIp": device["lanIp"],
                "subnetMask": device["subnetMask"],
                "vpnIp": "10.219.12.30" if connected else None,
                "status": "online" if device["online"] else "offline",
                "lastSeen": device.get("lastSeen"),
                "connectedUsers": list(device.get("connectedUsers") or []),
                "firmware": device.get("firmware"),
                "firmwareStatus": dict(device.get("firmwareStatus") or _unknown_firmware_status()),
            })
        return sorted(rows, key=lambda row: row["name"].lower())

    def _find_device(self, name_or_id):
        for device in self._devices:
            if str(device["id"]) == str(name_or_id) or device["name"] == name_or_id:
                return device
        raise Talk2MError("no device named %r in account Acme" % (name_or_id,))

    def connect(self, device_id):
        self._require_login()
        if self._status["state"] != State.IDLE:
            raise Talk2MError("already connected to %s"
                              % (self._status["device"] or {}).get("name"))
        device = self._find_device(device_id)

        self._status = dict(idle_status(), state=State.CONNECTING, device=dict(device))

        for step in STEPS:
            start_message, ok_message = _FAKE_STEP_MESSAGES[step]
            self._emit(Event(step, "start", start_message))
            time.sleep(self._delay)
            if self._fail_at == step:
                self._emit(Event(step, "fail", _FAKE_FAILURES[step]))
                self._connected = None
                self._status = idle_status()
                raise Talk2MError(_FAKE_FAILURES[step])
            self._advance(step, device)
            if step == "route":
                ok_message = self._route_message(device)
            self._emit(Event(step, "ok", ok_message))

        self._connected = device_id
        self._status = dict(self._status, state=State.CONNECTED, since=time.time())
        return self._status

    def _advance(self, step, device):
        """Fill in what each step produces, as the real session's _publish does."""
        if step == "tunnel":
            self._status = dict(self._status, ifname="tap0", vpnIp="10.219.12.44")
        elif step == "device":
            self._status = dict(self._status, gateway="10.219.12.30")
        elif step == "route":
            self._status = dict(self._status, **self._route_fields(device))

    @staticmethod
    def _collides(device):
        """The one canned device deliberately parked on a laptop-shaped subnet."""
        return device["lanIp"].startswith("192.168.1.")

    def _route_fields(self, device):
        lan = "%s.0/24" % device["lanIp"].rsplit(".", 1)[0]
        if self._collides(device):
            return {"routes": ["%s/32" % device["lanIp"]], "routeMode": "hosts",
                    "conflict": lan}
        return {"routes": [lan], "routeMode": "subnet", "conflict": None}

    def _route_message(self, device):
        fields = self._route_fields(device)
        if fields["routeMode"] == "hosts":
            return "%s overlaps a network you are already on; routed 1 host instead" % fields["conflict"]
        return "%s via 10.219.12.30" % fields["routes"][0]

    def disconnect(self):
        self._connected = None
        self._status = idle_status()

    def status(self):
        return dict(self._status)

    def stats(self):
        status = self.status()
        if status["state"] != State.CONNECTED:
            self._stats_base = None
            self._stats_sampled = False
            return stats_module.idle_stats()
        if self._stats_base is None:
            self._stats_base = self._clock()
        # A plausible idle-ish industrial link, so the GUI has something with
        # shape to render: steady trickle, occasional burst, 4G-ish latency.
        elapsed = max(0.0, self._clock() - self._stats_base)
        rx = int(4096 + elapsed * 2600)
        tx = int(1024 + elapsed * 700)
        have_baseline = self._stats_sampled
        sample = stats_module.idle_stats()
        sample.update({
            "ifname": status["ifname"],
            "rxBytes": rx,
            "txBytes": tx,
            "rxPackets": int(rx / 512),
            "txPackets": int(tx / 256),
            "rxDropped": 0,
            "txDropped": 0,
            "rxRate": 2600.0 if have_baseline else None,
            "txRate": 700.0 if have_baseline else None,
            "rtt": 38.5 + (elapsed % 7),
            "loss": 0.0,
        })
        self._stats_sampled = True
        return sample

    def dump(self, **kwargs):
        return {
            "meta": {"account": "Acme", "user": "bob", "deviceCount": len(self._devices),
                     "source": "FakeBackend"},
            "session": {"userCertificate": {"_redacted": "contains the VPN private key (pvk)"}},
            "devices": self._devices,
        }

    def logout(self):
        # Guarded rather than unconditional: main()'s `finally: backend.release()`
        # runs after every command, connect included, so a connect() this backend
        # itself refused (nothing here ever became CONNECTED) must not still
        # produce a disconnect() call on the way out -- the same "only tear down
        # what this invocation opened" rule Fix 1 applies to cmd_connect's own
        # cleanup, applied here too since release() reaches disconnect() by a
        # different path.
        if self._status["state"] != State.IDLE:
            self.disconnect()
        self._logged_in = False

    def release(self):
        # Mirrors DirectBackend only while this fake stands in for a session that
        # lives in this process (owns_tunnel), where releasing it and ending it
        # are the same thing. A test double that flips owns_tunnel off to stand
        # in for something like ServiceBackend must mirror *that* instead: the
        # session, and any tunnel it holds, belong to someone else and outlive
        # this call, so there is nothing here to end.
        if self.owns_tunnel:
            self.logout()

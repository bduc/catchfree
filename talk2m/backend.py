"""The seam every front-end programs against.

Three implementations: DirectBackend does the work in this process (and needs
root to connect), ServiceBackend will talk to the daemon over a socket in
phase 2, FakeBackend answers from canned data so the GUI can be built without
touching production Talk2M.
"""

import abc
import collections
from typing import List, NamedTuple, Optional

from . import dump as dump_module
from .errors import Talk2MError
from .protocol import Talk2M
from .session import ConnectSession

STATUS_NAMES = {1: "disabled", 2: "offline", 3: "online", 4: "waking", 5: "approval"}
LOG_LIMIT = 500


class LoginResult(NamedTuple):
    status: str                    # "ok" or "two_step_required"
    fleet: List[dict]
    two_step: Optional[dict] = None


def fleet_rows(startup):
    """StartupInfo -> the fleet as both front-ends want to show it."""
    connections = {c["deviceId"]: c
                   for c in (startup.get("DeviceConnectionInfos") or [])}
    rows = []
    for device in startup.get("deviceInfos") or []:
        info = connections.get(device["id"], {})
        rows.append({
            "id": device["id"],
            "name": device["name"],
            "sn": device.get("sn"),
            "description": device.get("description"),
            "lanIp": device.get("lanIp"),
            "subnetMask": device.get("subnetMask"),
            "vpnIp": info.get("vpnIp"),
            "status": STATUS_NAMES.get(info.get("connectionStatus"), "unknown"),
        })
    return sorted(rows, key=lambda row: row["name"].lower())


class Backend(abc.ABC):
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


class DirectBackend(Backend):
    """Everything in this process. Needs root to connect."""

    def __init__(self, server=None, api_factory=None, session_factory=None):
        factory = api_factory or (lambda srv: Talk2M(srv) if srv else Talk2M())
        self._api = factory(server)
        self._session_factory = session_factory or ConnectSession
        self._session = None
        self._subscribers = []
        self._log = collections.deque(maxlen=LOG_LIMIT)
        self._account = None
        self._user = None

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
        info = self._api.login(user, password, account, sms_code=sms_code, send_sms=send_sms)
        two_step = info.get("twoStepAuthenticationInfo")
        if two_step:
            return LoginResult("two_step_required", [], two_step)
        self._account, self._user = account, user
        self._session = self._session_factory(self._api, on_event=self._emit)
        return LoginResult("ok", fleet_rows(info))

    def _require_session(self):
        if self._session is None:
            raise Talk2MError("not logged in")
        return self._session

    def fleet(self):
        self._require_session()
        return fleet_rows(self._api.startup)

    def connect(self, device_id):
        return self._require_session().connect(device_id)

    def disconnect(self):
        if self._session is not None:
            self._session.disconnect()

    def status(self):
        if self._session is None:
            return {"state": "idle", "device": None}
        return self._session.status()

    def dump(self, **kwargs):
        self._require_session()
        return dump_module.collect(self._api, account=self._account, user=self._user, **kwargs)

    def logout(self):
        self.disconnect()
        self._api.logout()
        self._session = None

import copy
import threading
import unittest
from unittest import mock

from catchfree import stats
from catchfree.backend import (CONNECTION_INFO_TTL, DirectBackend, LoginResult,
                              decode_log_line, default_log_category, fleet_rows,
                              log_block)
from catchfree.errors import Fault, Talk2MError

STARTUP = {
    "token": "tok",
    "loggedUserInfo": {"id": 77},
    "accountPublicInfo": {"name": "Acme"},
    "deviceInfos": [
        {"id": 1, "name": "MACHINE-042", "sn": "1904-0031",
         "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"},
        {"id": 2, "name": "PUMP-7", "sn": "1904-0032",
         "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0"},
    ],
    "DeviceConnectionInfos": [
        {"deviceId": 1, "vpnIp": "10.0.0.5", "connectionStatus": 3},
        {"deviceId": 2, "vpnIp": None, "connectionStatus": 2},
    ],
}


class FakeApi:
    """Also stands in for Talk2M.device_connection_infos, the call
    DirectBackend._refresh_connections makes (see protocol.py's real method of
    the same name): `connections_response` is what it returns on the next call
    (defaulting to STARTUP's own DeviceConnectionInfos, unchanged, so a test
    that never touches this sees no difference from before this call existed),
    `fail_connections` makes it raise, and `connections_calls` / `connections_args`
    record every call exactly, the same convention FirmwareFakeApi/UserFakeApi
    below use for their own doubles.
    """

    def __init__(self, response=None, connections_response=None, fail_connections=False):
        # Deep-copied: STARTUP is a shared module-level fixture, and
        # test_sorted_by_name_case_insensitively mutates deviceInfos in place.
        # Without an independent copy per instance, that mutation would leak
        # into every other test defaulting to STARTUP.
        self.response = copy.deepcopy(response) if response is not None else copy.deepcopy(STARTUP)
        self.startup = None
        self.token = None
        self.user_id = None
        self.logged_out = False
        self.login_args = None
        self.connections_response = (copy.deepcopy(connections_response)
                                     if connections_response is not None else None)
        self.fail_connections = fail_connections
        self.connections_calls = 0
        self.connections_args = None

    def login(self, user, password, account, sms_code=None, send_sms=False):
        self.login_args = {"user": user, "password": password, "account": account,
                           "sms_code": sms_code, "send_sms": send_sms}
        if self.response.get("twoStepAuthenticationInfo"):
            return self.response
        self.startup = self.response
        self.token = self.response["token"]
        self.user_id = self.response["loggedUserInfo"]["id"]
        return self.response

    def logout(self):
        self.logged_out = True

    def device_connection_infos(self, device_ids):
        self.connections_calls += 1
        self.connections_args = list(device_ids)
        if self.fail_connections:
            raise Talk2MError("Access denied.", fault=Fault(1002, "AccessDenied",
                                                            "Access denied.", "", ""))
        if self.connections_response is not None:
            return copy.deepcopy(self.connections_response)
        return copy.deepcopy(self.startup.get("DeviceConnectionInfos") or [])


class FirmwareFakeApi(FakeApi):
    """FakeApi plus a controllable Firmwares double, for the firmware-fetch tests.

    `api()`/`_call()` mirror the shape backend._fetch_firmware actually calls
    through (see protocol.py's Talk2M.api/_call and dump.py's tests, which use
    the same convention): `api.api("Firmwares")` returns a namespace object,
    `api._call(fn, *args)` just runs `fn(*args)`. Returning self from api() and
    putting the two Firmwares methods directly on this class satisfies both
    without a second class.
    """

    def __init__(self, response=None, firmware_info=None, firmware_names=None,
                fail_info=False, fail_names=False):
        super().__init__(response)
        # The raw getDevicesFirmwareInformationAndFleetDescription result --
        # {"fleetGeneralDescription": ..., "deviceFirmwareInfoList": [...]}.
        self.firmware_info = firmware_info if firmware_info is not None else {
            "fleetGeneralDescription": "", "deviceFirmwareInfoList": []}
        # The raw getFirmwaresInformation result -- a plain list of FirmwareInfo dicts.
        self.firmware_names = firmware_names if firmware_names is not None else []
        self.fail_info = fail_info
        self.fail_names = fail_names
        self.info_calls = 0
        self.names_calls = 0
        self.info_args = None
        self.names_args = None

    def api(self, remote_class):
        assert remote_class == "Firmwares", remote_class
        return self

    @staticmethod
    def _call(fn, *args):
        return fn(*args)

    def getDevicesFirmwareInformationAndFleetDescription(self, token, device_ids, language):
        self.info_calls += 1
        self.info_args = (token, list(device_ids), language)
        if self.fail_info:
            raise RuntimeError("Firmwares.getDevicesFirmwareInformationAndFleetDescription boom")
        return self.firmware_info

    def getFirmwaresInformation(self, token, firmware_ids, language):
        self.names_calls += 1
        self.names_args = (token, list(firmware_ids), language)
        if self.fail_names:
            raise RuntimeError("Firmwares.getFirmwaresInformation boom")
        return self.firmware_names


def make_firmware_backend(**kwargs):
    api = FirmwareFakeApi(**kwargs)
    backend = DirectBackend(api_factory=lambda server: api)
    return backend, api


class FakeSession:
    def __init__(self, api, on_event=None):
        self.api = api
        self.on_event = on_event
        self.connected = None
        self.disconnected = False

    def connect(self, device_id):
        self.connected = device_id
        if self.on_event:
            self.on_event(_event("device", "ok", "connected"))
        return {"state": "connected", "device": {"id": device_id}}

    def disconnect(self):
        self.disconnected = True

    def status(self):
        return {"state": "connected" if self.connected else "idle"}


def _event(step, status, message):
    from catchfree.session import Event
    return Event(step, status, message)


def make_backend(response=None, clock=None, **api_kwargs):
    api = FakeApi(response, **api_kwargs)
    sessions = []

    def session_factory(the_api, on_event):
        session = FakeSession(the_api, on_event)
        sessions.append(session)
        return session

    kwargs = {"api_factory": lambda server: api, "session_factory": session_factory}
    if clock is not None:
        kwargs["clock"] = clock
    backend = DirectBackend(**kwargs)
    return backend, api, sessions


class LoginTests(unittest.TestCase):
    def test_returns_the_fleet_on_success(self):
        backend, _api, _sessions = make_backend()
        result = backend.login("Acme", "bob", "hunter2")
        self.assertIsInstance(result, LoginResult)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.fleet), 2)

    def test_two_step_is_reported_not_raised(self):
        challenge = {"twoStepAuthenticationInfo": {"remainingAttemptCount": 2,
                                                   "primaryPhoneNumberTail": "42"}}
        backend, _api, _sessions = make_backend(challenge)
        result = backend.login("Acme", "bob", "hunter2")
        self.assertEqual(result.status, "two_step_required")
        self.assertEqual(result.two_step["primaryPhoneNumberTail"], "42")
        self.assertEqual(result.fleet, [])

    def test_credentials_reach_the_protocol_layer_in_the_right_order(self):
        # Backend.login takes (account, user, password); Talk2M.login takes
        # (user, password, account). Transposing them fails only against
        # production, where a wrong account name is a real failed login.
        backend, api, _sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(
            api.login_args,
            {"account": "Acme", "user": "bob", "password": "hunter2",
             "sms_code": None, "send_sms": False},
        )

    def test_the_two_factor_arguments_are_forwarded(self):
        backend, api, _sessions = make_backend()
        backend.login("Acme", "bob", "hunter2", sms_code="123456", send_sms=True)
        self.assertEqual(api.login_args["sms_code"], "123456")
        self.assertTrue(api.login_args["send_sms"])

    def test_idle_status_has_the_same_keys_as_a_real_session(self):
        from catchfree.session import ConnectSession
        backend, _api, _sessions = make_backend()
        self.assertEqual(set(backend.status()), set(ConnectSession(api=None).status()))


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.backend, self.api, _sessions = make_backend()
        self.backend.login("Acme", "bob", "hunter2")

    def test_rows_carry_status_and_connection_info(self):
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["MACHINE-042"]["status"], "online")
        self.assertEqual(rows["MACHINE-042"]["vpnIp"], "10.0.0.5")
        self.assertEqual(rows["PUMP-7"]["status"], "offline")
        self.assertIsNone(rows["PUMP-7"]["vpnIp"])

    def test_sorted_by_name_case_insensitively(self):
        self.api.startup["deviceInfos"].append(
            {"id": 3, "name": "aaa-first", "lanIp": None, "subnetMask": None})
        self.assertEqual([row["name"] for row in self.backend.fleet()],
                         ["aaa-first", "MACHINE-042", "PUMP-7"])

    def test_unknown_status_code_does_not_explode(self):
        self.api.startup["DeviceConnectionInfos"] = [{"deviceId": 1, "connectionStatus": 99}]
        rows = {row["name"]: row for row in self.backend.fleet()}
        self.assertEqual(rows["MACHINE-042"]["status"], "unknown")


class FleetRowsTests(unittest.TestCase):
    def test_a_connection_status_absent_from_status_names_maps_to_unknown(self):
        # cmd_list renders this as "?" -- a regression here silently shows the
        # wrong status for any device whose connectionStatus Talk2M adds later.
        startup = {
            "deviceInfos": [{"id": 1, "name": "MACHINE-042"}],
            "DeviceConnectionInfos": [{"deviceId": 1, "connectionStatus": 99}],
        }
        rows = fleet_rows(startup)
        self.assertEqual(rows[0]["status"], "unknown")

    @staticmethod
    def _one_row(connection_info):
        startup = {
            "deviceInfos": [{"id": 1, "name": "MACHINE-042"}],
            "DeviceConnectionInfos": [dict(connection_info, deviceId=1)],
        }
        return fleet_rows(startup)[0]

    def test_a_datetime_converts_to_an_iso_string(self):
        # protocol.py's ServerProxy(use_builtin_types=True) is what hands a real
        # datetime.datetime back for a dateTime.iso8601 field; fleet_rows must not
        # let it escape as-is -- rows cross a socket and get JSON-encoded.
        import datetime
        seen = datetime.datetime(2026, 9, 4, 12, 30, 0)
        row = self._one_row({"lastStatusDate": seen})
        self.assertEqual(row["lastSeen"], seen.isoformat())
        self.assertIsInstance(row["lastSeen"], str)

    def test_a_string_passes_through_unchanged(self):
        # e.g. a row that has already round-tripped through the daemon once.
        row = self._one_row({"lastStatusDate": "2026-09-04T12:30:00"})
        self.assertEqual(row["lastSeen"], "2026-09-04T12:30:00")

    def test_an_absent_key_yields_none(self):
        row = self._one_row({})
        self.assertIsNone(row["lastSeen"])

    def test_a_null_value_yields_none(self):
        row = self._one_row({"lastStatusDate": None})
        self.assertIsNone(row["lastSeen"])

    def test_a_malformed_value_does_not_raise(self):
        for bogus in (42, 3.14, ["not", "a", "date"], {"nested": "dict"}, object()):
            row = self._one_row({"lastStatusDate": bogus})
            self.assertIsNone(row["lastSeen"], "malformed lastStatusDate must not raise or "
                                                "leak the raw value")

    def test_connected_users_defaults_to_an_empty_list(self):
        self.assertEqual(self._one_row({})["connectedUsers"], [])
        self.assertEqual(self._one_row({"connectedUserIds": None})["connectedUsers"], [])

    def test_connected_users_become_holder_dicts(self):
        # Without my_id/user_map (both default to None -- the state before any
        # session exists at all) every id reads as "not us, name unknown".
        row = self._one_row({"connectedUserIds": [12, 47]})
        self.assertEqual(row["connectedUsers"], [
            {"id": 12, "name": None, "isMe": False},
            {"id": 47, "name": None, "isMe": False},
        ])

    def test_holders_resolve_names_and_is_me_when_given(self):
        startup = {
            "deviceInfos": [{"id": 1, "name": "MACHINE-042"}],
            "DeviceConnectionInfos": [
                {"deviceId": 1, "connectedUserIds": [77, 12]}],
        }
        row = fleet_rows(startup, my_id=77,
                         user_map={77: {"fullName": "Ann De Keyser"}})[0]
        by_id = {h["id"]: h for h in row["connectedUsers"]}
        self.assertEqual(by_id[77], {"id": 77, "name": "Ann De Keyser", "isMe": True})
        # 12 was never in user_map: unresolved, and NOT us.
        self.assertEqual(by_id[12], {"id": 12, "name": None, "isMe": False})

    def test_a_malformed_connected_users_does_not_raise(self):
        for bogus in (42, "not-a-list", {"nested": "dict"}):
            row = self._one_row({"connectedUserIds": bogus})
            self.assertEqual(row["connectedUsers"], [])

    def test_an_unhashable_item_inside_connected_users_does_not_raise(self):
        # A shape Talk2M has never been observed to send -- a list or dict as
        # one of connectedUserIds' own entries -- but the same "degrade, do
        # not raise" rule applies here as everywhere else in this module.
        row = self._one_row({"connectedUserIds": [77, ["bogus"]]})
        by_id = {repr(h["id"]): h for h in row["connectedUsers"]}
        self.assertEqual(by_id["77"], {"id": 77, "name": None, "isMe": False})
        self.assertIsNone(by_id["['bogus']"]["name"])

    def test_every_row_has_both_new_keys_even_with_no_connection_info_at_all(self):
        # A device Talk2M lists with no DeviceConnectionInfos entry at all --
        # not even an empty one -- must still get both keys, not a KeyError
        # later in cmd_list or the GUI.
        startup = {"deviceInfos": [{"id": 1, "name": "MACHINE-042"}],
                  "DeviceConnectionInfos": []}
        row = fleet_rows(startup)[0]
        self.assertIn("lastSeen", row)
        self.assertIn("connectedUsers", row)
        self.assertIsNone(row["lastSeen"])
        self.assertEqual(row["connectedUsers"], [])


class ConnectionRefreshTests(unittest.TestCase):
    """DirectBackend._refresh_connections: the fix for 'the fleet's live state
    is frozen at login'. STARTUP's own DeviceConnectionInfos (see the module
    fixture above) has device 1 online with no holders and device 2 offline;
    `connections_response`/`fail_connections` on FakeApi (see above) control
    what a live Connection.getDeviceConnectionInfos refresh answers with.
    """

    UPDATED = [
        {"deviceId": 1, "vpnIp": "10.9.9.9", "connectionStatus": 5,
         "connectedUserIds": [77], "lastStatusDate": "2026-09-06T10:00:00"},
        {"deviceId": 2, "vpnIp": None, "connectionStatus": 2},
    ]

    def test_fleet_reflects_a_connection_made_after_login_without_relogin(self):
        # The user's actual bug: connect to a device, then ask for the fleet
        # again in the SAME session -- no second login anywhere in this test.
        backend, _api, _sessions = make_backend(
            connections_response=self.UPDATED, clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        before = {row["id"]: row for row in backend.fleet()}
        self.assertEqual(before[1]["connectedUsers"], [],
                         "nothing should show us holding it before connect() ran")
        backend.connect(1)
        after = {row["id"]: row for row in backend.fleet()}
        holder_ids = {h["id"] for h in after[1]["connectedUsers"]}
        self.assertIn(77, holder_ids, "fleet() still shows the login-time snapshot "
                                      "after a connection made in this same session")

    def test_status_vpnip_connectedusers_lastseen_all_come_from_the_refresh(self):
        backend, _api, _sessions = make_backend(
            connections_response=self.UPDATED, clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)  # invalidates the cache so the next fleet() refreshes
        row = [r for r in backend.fleet() if r["id"] == 1][0]
        self.assertEqual(row["vpnIp"], "10.9.9.9")
        self.assertEqual(row["status"], "approval")  # connectionStatus 5, not STARTUP's 3
        self.assertEqual(row["lastSeen"], "2026-09-06T10:00:00")
        self.assertTrue(any(h["id"] == 77 for h in row["connectedUsers"]))

    def test_static_fields_are_never_refetched_and_stay_from_the_login_snapshot(self):
        backend, api, _sessions = make_backend(
            connections_response=self.UPDATED, clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        device_infos_before = api.startup["deviceInfos"]
        backend.connect(1)
        row = [r for r in backend.fleet() if r["id"] == 1][0]
        # The refresh replaced DeviceConnectionInfos but the static half --
        # name/sn/lanIp/subnetMask, sourced from deviceInfos -- must be the
        # exact same object the login snapshot built, never re-fetched.
        self.assertIs(api.startup["deviceInfos"], device_infos_before)
        self.assertEqual(row["name"], "MACHINE-042")
        self.assertEqual(row["sn"], "1904-0031")
        self.assertEqual(row["lanIp"], "192.168.77.1")
        self.assertEqual(row["subnetMask"], "255.255.255.0")

    def test_a_faulting_refresh_still_returns_a_usable_fleet(self):
        # What a caller CAN conclude: the fleet exists and every row has every
        # key. What it CANNOT conclude: that "status"/"vpnIp"/"connectedUsers"/
        # "lastSeen" are current -- they may be exactly as stale as the last
        # successful refresh (here, the login snapshot itself, since the very
        # first refresh attempt is the one that fails).
        backend, _api, _sessions = make_backend(fail_connections=True, clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)  # forces a refresh attempt on the next fleet()
        rows = backend.fleet()
        self.assertEqual(len(rows), 2,
                         "a connection-info fault must not drop a device from the fleet")
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id[1]["vpnIp"], "10.0.0.5", "falls back to the last good snapshot")
        self.assertEqual(by_id[1]["status"], "online")

    def test_a_fresh_login_does_not_immediately_refetch_connections(self):
        # StartupInfo already carries a fresh DeviceConnectionInfos snapshot --
        # login() stamps the cache as of that answer, so the very next fleet()
        # call (login()'s own, and any immediately following it) must not spend
        # a redundant round trip asking Talk2M for what it was just told.
        backend, api, _sessions = make_backend(clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        backend.fleet()
        self.assertEqual(api.connections_calls, 0)

    def test_a_burst_of_fleet_calls_costs_one_refresh_not_one_per_call(self):
        # The caching decision, made observable: a render (or a poll tick) that
        # calls fleet() several times in a row must not turn into one Talk2M
        # round trip per call.
        backend, api, _sessions = make_backend(clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)  # invalidates the cache exactly once
        backend.fleet()
        backend.fleet()
        backend.fleet()
        self.assertEqual(api.connections_calls, 1)

    def test_a_second_call_within_the_ttl_does_not_refetch(self):
        now = [1000.0]
        backend, api, _sessions = make_backend(clock=lambda: now[0])
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.fleet()
        self.assertEqual(api.connections_calls, 1)
        now[0] += CONNECTION_INFO_TTL - 0.5
        backend.fleet()
        self.assertEqual(api.connections_calls, 1, "refetched before the TTL elapsed")

    def test_a_call_past_the_ttl_refetches(self):
        now = [1000.0]
        backend, api, _sessions = make_backend(clock=lambda: now[0])
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.fleet()
        self.assertEqual(api.connections_calls, 1)
        now[0] += CONNECTION_INFO_TTL + 0.5
        backend.fleet()
        self.assertEqual(api.connections_calls, 2, "did not refetch once the TTL elapsed")

    def test_a_faulting_refresh_still_backs_off_by_the_ttl(self):
        # A role-gated or flaky refresh must not be retried on every single
        # fleet() call while it keeps failing -- same "do not hammer it" rule
        # _fetch_firmware/_fetch_users/_fetch_log_categories already follow.
        now = [1000.0]
        backend, api, _sessions = make_backend(fail_connections=True, clock=lambda: now[0])
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.fleet()
        backend.fleet()
        self.assertEqual(api.connections_calls, 1)
        now[0] += CONNECTION_INFO_TTL + 0.5
        backend.fleet()
        self.assertEqual(api.connections_calls, 2)

    def test_disconnect_also_forces_the_next_fleet_call_to_refresh(self):
        backend, api, _sessions = make_backend(clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.fleet()
        self.assertEqual(api.connections_calls, 1)
        backend.disconnect()
        backend.fleet()
        self.assertEqual(api.connections_calls, 2,
                         "a disconnect must not wait out the ttl to be reflected either")

    def test_the_id_list_asked_for_is_every_device_in_the_fleet(self):
        backend, api, _sessions = make_backend(clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.fleet()
        self.assertEqual(sorted(api.connections_args), [1, 2])

    def test_the_cache_is_dropped_on_logout(self):
        backend, api, _sessions = make_backend(clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.fleet()
        self.assertEqual(api.connections_calls, 1)
        backend.logout()
        backend.login("Acme", "bob", "hunter2")
        # A fresh login's own StartupInfo is fresh again, same as the very
        # first login -- no immediate refetch needed (see
        # test_a_fresh_login_does_not_immediately_refetch_connections).
        self.assertEqual(api.connections_calls, 1)

    def test_no_device_ids_skips_the_call_entirely(self):
        backend, api, _sessions = make_backend(
            response={"token": "tok", "loggedUserInfo": {"id": 77},
                     "accountPublicInfo": {"name": "Acme"},
                     "deviceInfos": [], "DeviceConnectionInfos": []},
            clock=lambda: 1000.0)
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(backend.fleet(), [])
        self.assertEqual(api.connections_calls, 0)


class ReloginTests(unittest.TestCase):
    def test_a_second_login_re_attaches_instead_of_replacing_the_session(self):
        # The daemon holds one DirectBackend and the CLI logs in on every run, so
        # a second `catchfree status` must not build a new session: the old one is
        # holding openvpn, the routes, and a device connected on the account.
        backend, _api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(len(sessions), 1, "a second login built a new session")

    def test_a_different_user_is_refused_while_a_tunnel_is_up(self):
        from catchfree.errors import Talk2MError
        backend, _api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        with self.assertRaises(Talk2MError):
            backend.login("Acme", "someone-else", "hunter2")
        self.assertEqual(len(sessions), 1)
        self.assertEqual(backend.status()["state"], "connected")


class ConnectTests(unittest.TestCase):
    def test_connect_delegates_to_the_session(self):
        backend, _api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        self.assertEqual(sessions[0].connected, 1)

    def test_events_reach_subscribers(self):
        backend, _api, _sessions = make_backend()
        seen = []
        backend.subscribe(seen.append)
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        self.assertEqual([e.step for e in seen], ["device"])

    def test_logs_keep_recent_events(self):
        backend, _api, _sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        self.assertEqual(len(backend.logs()), 1)

    def test_connect_without_logging_in_is_refused(self):
        from catchfree.errors import Talk2MError
        backend, _api, _sessions = make_backend()
        with self.assertRaises(Talk2MError):
            backend.connect(1)


class LogoutTests(unittest.TestCase):
    def test_disconnects_then_logs_out(self):
        backend, api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        backend.logout()
        self.assertTrue(sessions[0].disconnected)
        self.assertTrue(api.logged_out)


CONNECTED_STATUS = {"state": "connected", "ifname": "tap0", "gateway": "1.2.3.4"}
COUNTERS = {"rxBytes": 1000, "txBytes": 500, "rxPackets": 10, "txPackets": 5,
            "rxDropped": 0, "txDropped": 0}


class StatsTests(unittest.TestCase):
    """DirectBackend.stats() had no coverage at all before this.

    FakeSession's status() only ever reported {"state": ...}; these tests
    override it per-scenario to also carry "ifname"/"gateway", which is all
    DirectBackend.stats() reads off it.
    """

    def _connected_backend(self):
        backend, _api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        session = sessions[0]
        session.status = lambda: dict(CONNECTED_STATUS)
        return backend, session

    def test_not_connected_returns_idle_stats(self):
        backend, _api, _sessions = make_backend()
        self.assertEqual(backend.stats(), stats.idle_stats())

    def test_connected_stats_have_exactly_the_declared_keys(self):
        backend, _session = self._connected_backend()
        with mock.patch("catchfree.stats.read_counters", return_value=dict(COUNTERS)), \
             mock.patch("catchfree.stats.probe_rtt", return_value=(1.2, 0.0)):
            got = backend.stats()
        self.assertEqual(set(got), set(stats.STATS_KEYS))

    def test_probe_rtt_is_not_called_when_not_connected(self):
        backend, _api, _sessions = make_backend()
        with mock.patch("catchfree.stats.probe_rtt") as probe:
            backend.stats()
        probe.assert_not_called()

    def test_the_sampler_baseline_is_reset_when_the_tunnel_goes_down(self):
        # Without the reset, a reconnect that recycles the same interface name
        # (tap0 torn down, a fresh tap0 built with the same name) would
        # difference its first real sample against the previous connection's
        # stale counters and could report a huge fabricated rate instead of
        # "no baseline yet". Proven to discriminate below by removing the
        # reset and watching this fail.
        backend, session = self._connected_backend()
        with mock.patch("catchfree.stats.read_counters", return_value=dict(COUNTERS)), \
             mock.patch("catchfree.stats.probe_rtt", return_value=(None, None)):
            backend.stats()  # establishes a baseline for tap0

        session.status = lambda: {"state": "idle"}
        backend.stats()  # tunnel down -- the baseline must be dropped here

        session.status = lambda: dict(CONNECTED_STATUS)
        recycled_counters = {"rxBytes": 10_000_000, "txBytes": 5_000_000, "rxPackets": 20,
                              "txPackets": 20, "rxDropped": 0, "txDropped": 0}
        with mock.patch("catchfree.stats.read_counters", return_value=recycled_counters), \
             mock.patch("catchfree.stats.probe_rtt", return_value=(None, None)):
            sample = backend.stats()

        self.assertIsNone(sample["rxRate"],
                          "a recycled interface name fabricated a rate against a stale baseline")
        self.assertIsNone(sample["txRate"])


class StatsConcurrencyTests(unittest.TestCase):
    """The daemon shares one DirectBackend across every client thread."""

    def _connected_backend(self):
        backend, _api, sessions = make_backend()
        backend.login("Acme", "bob", "hunter2")
        backend.connect(1)
        session = sessions[0]
        session.status = lambda: dict(CONNECTED_STATUS)
        return backend, session

    def test_the_sampler_lock_serializes_concurrent_callers(self):
        backend, _session = self._connected_backend()
        entered = threading.Event()
        release = threading.Event()
        calls = []
        real_sample = backend._sampler.sample

        def blocking_sample(ifname, root=stats.SYS_NET):
            calls.append("start")
            entered.set()
            release.wait(5)
            result = real_sample(ifname, root=root)
            calls.append("end")
            return result

        backend._sampler.sample = blocking_sample
        with mock.patch("catchfree.stats.read_counters", return_value=dict(COUNTERS)), \
             mock.patch("catchfree.stats.probe_rtt", return_value=(None, None)):
            first = threading.Thread(target=backend.stats, daemon=True)
            first.start()
            self.assertTrue(entered.wait(2), "the first caller never reached the sampler")
            entered.clear()

            second = threading.Thread(target=backend.stats, daemon=True)
            second.start()
            # The lock is still held by the first call (blocked inside
            # blocking_sample), so the second must not have entered it yet.
            self.assertFalse(entered.wait(0.3),
                             "a second caller entered the sampler while the lock was held")

            release.set()
            first.join(5)
            self.assertTrue(entered.wait(2), "the second caller never got the lock")
            second.join(5)

        self.assertEqual(calls, ["start", "end", "start", "end"])

    def test_the_sampler_lock_is_not_held_across_probe_rtt(self):
        # A hard-won invariant elsewhere in this project: never hold a lock
        # across a blocking backend call. probe_rtt shells out to `ping` and
        # can block for up to a second; holding the sampler lock across it
        # would serialize every stats() caller behind that subprocess.
        backend, _session = self._connected_backend()
        entered_probe = threading.Event()
        release_probe = threading.Event()

        def slow_probe_rtt(address, **kwargs):
            # Only the first call blocks. If the sampler lock wrongly wrapped
            # this call, the second thread would never even reach here until
            # the first returned -- it would still be waiting to acquire the
            # lock, not waiting on this event. Making every call block would
            # not tell the two cases apart.
            if not entered_probe.is_set():
                entered_probe.set()
                release_probe.wait(5)
            return (12.0, 0.0)

        results = []
        with mock.patch("catchfree.stats.read_counters", return_value=dict(COUNTERS)), \
             mock.patch("catchfree.stats.probe_rtt", side_effect=slow_probe_rtt):
            first = threading.Thread(target=backend.stats, daemon=True)
            first.start()
            self.assertTrue(entered_probe.wait(2), "probe_rtt never started")

            second = threading.Thread(target=lambda: results.append(backend.stats()),
                                      daemon=True)
            second.start()
            second.join(1.0)
            self.assertFalse(second.is_alive(),
                             "a second caller blocked behind the first call's probe_rtt")
            self.assertTrue(results and results[0]["ifname"] == "tap0")

            release_probe.set()
            first.join(5)


class FirmwareTests(unittest.TestCase):
    """DirectBackend's firmware cache: fetched once per session, degrades to
    unknown on any failure, never lets a firmware problem touch the rest of
    the fleet row.
    """

    def test_the_hms_typo_key_is_the_one_actually_read(self):
        # DeviceFirmwareInfo.java really does spell it "currentFirwareVersionId"
        # (see CLAUDE.md/PROTOCOL.md) -- that is the key on the wire.
        backend, _api = make_firmware_backend(
            firmware_info={"deviceFirmwareInfoList": [
                {"deviceId": 1, "currentFirwareVersionId": 501, "status": 1,
                 "statusText": "Up to date", "securityUpgradeVersion": ""},
            ]},
            firmware_names=[{"firmwareId": 501, "name": "13.2s0"}],
        )
        backend.login("Acme", "bob", "hunter2")
        row = [r for r in backend.fleet() if r["id"] == 1][0]
        self.assertEqual(row["firmware"], "13.2s0")

    def test_the_correctly_spelled_key_does_not_exist_on_the_wire(self):
        backend, _api = make_firmware_backend(
            firmware_info={"deviceFirmwareInfoList": [
                {"deviceId": 1, "currentFirmwareVersionId": 501, "status": 1,
                 "statusText": "Up to date"},
            ]},
            firmware_names=[{"firmwareId": 501, "name": "13.2s0"}],
        )
        backend.login("Acme", "bob", "hunter2")
        row = [r for r in backend.fleet() if r["id"] == 1][0]
        self.assertIsNone(row["firmware"],
                          "the correctly-spelled key must not be read")

    def test_version_ids_map_to_names(self):
        backend, _api = make_firmware_backend(
            firmware_info={"deviceFirmwareInfoList": [
                {"deviceId": 1, "currentFirwareVersionId": 501, "status": 1,
                 "statusText": "Up to date"},
                {"deviceId": 2, "currentFirwareVersionId": 480, "status": 2,
                 "statusText": "Security update available",
                 "securityUpgradeVersion": "10.3s0"},
            ]},
            firmware_names=[{"firmwareId": 501, "name": "13.2s0"},
                           {"firmwareId": 480, "name": "10.2s0"}],
        )
        backend.login("Acme", "bob", "hunter2")
        rows = {r["id"]: r for r in backend.fleet()}
        self.assertEqual(rows[1]["firmware"], "13.2s0")
        self.assertEqual(rows[2]["firmware"], "10.2s0")
        self.assertTrue(rows[2]["firmwareStatus"]["securityUpgradeAvailable"])
        self.assertFalse(rows[1]["firmwareStatus"]["securityUpgradeAvailable"])
        self.assertEqual(rows[1]["firmwareStatus"]["statusText"], "Up to date")

    def test_a_device_the_firmware_call_never_mentions_gets_none_and_unknown_status(self):
        backend, _api = make_firmware_backend(
            firmware_info={"deviceFirmwareInfoList": [
                {"deviceId": 1, "currentFirwareVersionId": 501, "status": 1,
                 "statusText": "Up to date"},
            ]},  # device 2 (PUMP-7) is not mentioned at all
            firmware_names=[{"firmwareId": 501, "name": "13.2s0"}],
        )
        backend.login("Acme", "bob", "hunter2")
        row = [r for r in backend.fleet() if r["id"] == 2][0]
        self.assertIsNone(row["firmware"])
        self.assertEqual(row["firmwareStatus"],
                         {"status": None, "statusText": None, "securityUpgradeAvailable": None})

    def test_a_faulting_first_call_leaves_the_fleet_intact(self):
        backend, _api = make_firmware_backend(fail_info=True)
        backend.login("Acme", "bob", "hunter2")
        rows = backend.fleet()
        self.assertEqual(len(rows), 2, "a firmware fault must not drop a device from the fleet")
        for row in rows:
            self.assertIsNone(row["firmware"])
            self.assertEqual(row["firmwareStatus"],
                             {"status": None, "statusText": None, "securityUpgradeAvailable": None})
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(by_id[1]["vpnIp"], "10.0.0.5")
        self.assertEqual(by_id[1]["status"], "online")
        self.assertEqual(by_id[2]["status"], "offline")

    def test_a_faulting_second_call_keeps_status_and_security_but_drops_the_name(self):
        backend, _api = make_firmware_backend(
            firmware_info={"deviceFirmwareInfoList": [
                {"deviceId": 1, "currentFirwareVersionId": 501, "status": 2,
                 "statusText": "Security update available",
                 "securityUpgradeVersion": "10.3s0"},
            ]},
            fail_names=True,
        )
        backend.login("Acme", "bob", "hunter2")
        row = [r for r in backend.fleet() if r["id"] == 1][0]
        self.assertIsNone(row["firmware"])
        self.assertEqual(row["firmwareStatus"]["status"], 2)
        self.assertEqual(row["firmwareStatus"]["statusText"], "Security update available")
        self.assertTrue(row["firmwareStatus"]["securityUpgradeAvailable"])

    def test_an_unexpected_shape_does_not_raise(self):
        for bogus in (None, [], "not a dict", 42,
                     {"deviceFirmwareInfoList": "not a list"},
                     {"deviceFirmwareInfoList": ["not", "dicts"]},
                     {"deviceFirmwareInfoList": [{"currentFirwareVersionId": 501}]}):  # no deviceId
            backend, api = make_firmware_backend()
            api.firmware_info = bogus  # bypass __init__'s None-means-default handling
            backend.login("Acme", "bob", "hunter2")
            rows = backend.fleet()
            self.assertEqual(len(rows), 2, "malformed firmware info (%r) must not drop devices"
                             % (bogus,))
            for row in rows:
                self.assertIsNone(row["firmware"], "malformed firmware info (%r) leaked a value"
                                  % (bogus,))

    def test_fetched_once_per_session_not_once_per_fleet_call(self):
        backend, api = make_firmware_backend(
            firmware_info={"deviceFirmwareInfoList": [
                {"deviceId": 1, "currentFirwareVersionId": 501, "status": 1,
                 "statusText": "Up to date"},
            ]},
            firmware_names=[{"firmwareId": 501, "name": "13.2s0"}],
        )
        backend.login("Acme", "bob", "hunter2")  # already populates the cache
        backend.fleet()
        backend.fleet()
        backend.fleet()
        self.assertEqual(api.info_calls, 1)
        self.assertEqual(api.names_calls, 1)

    def test_no_device_ids_skips_the_call_entirely(self):
        backend, api = make_firmware_backend(response={
            "token": "tok", "loggedUserInfo": {"id": 77},
            "accountPublicInfo": {"name": "Acme"},
            "deviceInfos": [], "DeviceConnectionInfos": [],
        })
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(backend.fleet(), [])
        self.assertEqual(api.info_calls, 0)

    def test_the_cache_is_dropped_on_logout(self):
        backend, api = make_firmware_backend(
            firmware_info={"deviceFirmwareInfoList": [
                {"deviceId": 1, "currentFirwareVersionId": 501, "status": 1,
                 "statusText": "Up to date"},
            ]},
            firmware_names=[{"firmwareId": 501, "name": "13.2s0"}],
        )
        backend.login("Acme", "bob", "hunter2")
        backend.fleet()
        self.assertEqual(api.info_calls, 1)
        backend.logout()
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(api.info_calls, 2,
                         "logging back in must re-fetch, not reuse a stale cache")

    def test_upgradeFirmware_is_never_called_from_the_backend_module(self):
        # It writes and acts on real hardware at a customer site -- CLAUDE.md and
        # this task are explicit that only the two read-only Firmwares calls this
        # module actually uses may ever be called. A source-level check because
        # there is no code path left to unit-test the *absence* of a call from --
        # looks for actual call syntax, not the bare word, so a comment
        # explaining the rule (like this test, and like backend.py's own
        # docstring) does not trip its own guard.
        import inspect
        from catchfree import backend as backend_module
        self.assertNotIn("upgradeFirmware(", inspect.getsource(backend_module))


STARTUP_WITH_HOLDERS = {
    "token": "tok",
    "loggedUserInfo": {"id": 77},
    "accountPublicInfo": {"name": "Acme"},
    "deviceInfos": [
        {"id": 1, "name": "MACHINE-042", "sn": "1904-0031",
         "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"},
        {"id": 2, "name": "PUMP-7", "sn": "1904-0032",
         "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0"},
    ],
    "DeviceConnectionInfos": [
        {"deviceId": 1, "vpnIp": None, "connectionStatus": 3, "connectedUserIds": [77]},
        {"deviceId": 2, "vpnIp": None, "connectionStatus": 3, "connectedUserIds": [58204, 90210]},
    ],
}


class UserFakeApi(FakeApi):
    """FakeApi plus a controllable User.getInfos double, for the holder-name tests.

    Same convention as FirmwareFakeApi/LogFakeApi above: `api()` returns self,
    `_call(fn, *args)` just runs it, and every call is recorded so the
    "requested once, only for ids that actually appear" tests can assert on it
    exactly.
    """

    def __init__(self, response=None, user_infos=None, fail=False, **kwargs):
        super().__init__(response, **kwargs)
        self.user_infos = user_infos if user_infos is not None else []
        self.fail = fail
        self.calls = []

    def api(self, remote_class):
        assert remote_class == "User", remote_class
        return self

    @staticmethod
    def _call(fn, *args):
        return fn(*args)

    def getInfos(self, token, user_ids):
        self.calls.append((token, list(user_ids)))
        if self.fail:
            raise Talk2MError("Access denied.", fault=Fault(1002, "AccessDenied",
                                                            "Access denied.", "", ""))
        return self.user_infos


def make_user_backend(response=None, clock=None, **kwargs):
    api = UserFakeApi(response=response, **kwargs)
    backend = DirectBackend(api_factory=lambda server: api,
                            **({"clock": clock} if clock is not None else {}))
    return backend, api


class HolderTests(unittest.TestCase):
    """DirectBackend's holder-name resolution: fetched once per session, only
    for ids that actually appear in connectedUsers across the fleet, degrades
    to an unknown name (never a blank, never a guess) on any failure, and
    "is this us" is decided by id, never by name.
    """

    def test_only_ids_that_appear_in_connected_users_are_requested(self):
        backend, api = make_user_backend(
            response=STARTUP_WITH_HOLDERS,
            user_infos=[{"id": 77, "userName": "adk", "fullName": "Ann De Keyser"},
                       {"id": 58204, "userName": "jpeeters", "fullName": "Jan Peeters"}])
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(set(api.calls[0][1]), {77, 58204, 90210})

    def test_names_resolve_from_the_batched_answer(self):
        backend, _api = make_user_backend(
            response=STARTUP_WITH_HOLDERS,
            user_infos=[{"id": 58204, "userName": "jpeeters", "fullName": "Jan Peeters"}])
        result = backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in result.fleet}
        pump = {h["id"]: h for h in rows["PUMP-7"]["connectedUsers"]}
        self.assertEqual(pump[58204]["name"], "Jan Peeters")

    def test_an_unresolvable_id_keeps_its_id_and_reports_an_unknown_name(self):
        # 90210 is in connectedUserIds but User.getInfos never mentions it.
        backend, _api = make_user_backend(
            response=STARTUP_WITH_HOLDERS,
            user_infos=[{"id": 58204, "userName": "jpeeters", "fullName": "Jan Peeters"}])
        result = backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in result.fleet}
        pump = {h["id"]: h for h in rows["PUMP-7"]["connectedUsers"]}
        self.assertIsNone(pump[90210]["name"])
        self.assertEqual(pump[90210]["id"], 90210)
        self.assertFalse(pump[90210]["isMe"])

    def test_is_me_is_decided_by_id_not_by_name(self):
        # An id that matches my_id is us even with a name that looks nothing
        # like "me"; an id that does not match is never us, no matter what
        # its name says.
        backend, _api = make_user_backend(
            response=STARTUP_WITH_HOLDERS,
            user_infos=[{"id": 77, "userName": "someone-else-entirely",
                        "fullName": "Someone Else Entirely"}])
        result = backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in result.fleet}
        machine = {h["id"]: h for h in rows["MACHINE-042"]["connectedUsers"]}
        self.assertTrue(machine[77]["isMe"])
        self.assertEqual(machine[77]["name"], "Someone Else Entirely")

    def test_fetched_once_per_session_not_once_per_fleet_call(self):
        backend, api = make_user_backend(
            response=STARTUP_WITH_HOLDERS,
            user_infos=[{"id": 77, "userName": "adk", "fullName": "Ann De Keyser"}])
        backend.login("Acme", "bob", "hunter2")  # already populates the cache
        backend.fleet()
        backend.fleet()
        backend.fleet()
        self.assertEqual(len(api.calls), 1)

    def test_no_connected_users_at_all_skips_the_call_entirely(self):
        backend, api = make_user_backend(response={
            "token": "tok", "loggedUserInfo": {"id": 77},
            "accountPublicInfo": {"name": "Acme"},
            "deviceInfos": [{"id": 1, "name": "MACHINE-042"}],
            "DeviceConnectionInfos": [],
        })
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(api.calls, [])

    def test_the_cache_is_dropped_on_logout(self):
        backend, api = make_user_backend(
            response=STARTUP_WITH_HOLDERS,
            user_infos=[{"id": 77, "userName": "adk", "fullName": "Ann De Keyser"}])
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(len(api.calls), 1)
        backend.logout()
        backend.login("Acme", "bob", "hunter2")
        self.assertEqual(len(api.calls), 2,
                         "logging back in must re-fetch, not reuse a stale cache")

    def test_a_faulting_getInfos_leaves_the_fleet_intact(self):
        backend, _api = make_user_backend(response=STARTUP_WITH_HOLDERS, fail=True)
        result = backend.login("Acme", "bob", "hunter2")
        rows = {row["name"]: row for row in result.fleet}
        self.assertEqual(len(result.fleet), 2, "a getInfos fault must not drop a device")
        pump = {h["id"]: h for h in rows["PUMP-7"]["connectedUsers"]}
        self.assertIsNone(pump[58204]["name"])
        self.assertIsNone(pump[90210]["name"])
        self.assertEqual(pump[58204]["id"], 58204)
        self.assertEqual(rows["MACHINE-042"]["status"], "online")

    def test_email_never_enters_the_cache(self):
        # A fleet row travels to a browser; email is not needed to answer "who
        # has this open" and must never be one of the fields kept off UserInfo.
        backend, _api = make_user_backend(
            response=STARTUP_WITH_HOLDERS,
            user_infos=[{"id": 77, "userName": "adk", "fullName": "Ann De Keyser",
                        "email": "ann@example.test"}])
        backend.login("Acme", "bob", "hunter2")
        self.assertNotIn("email", backend._ensure_users()[77])

    def test_the_only_call_this_test_class_makes_is_getInfos(self):
        import inspect
        import re
        from catchfree import backend as backend_module
        found = set(re.findall(r'"User"\)\.(\w+)', inspect.getsource(backend_module)))
        self.assertEqual(found, {"getInfos"})


STARTUP_HELD_BY_NOBODY = copy.deepcopy(STARTUP_WITH_HOLDERS)
for _info in STARTUP_HELD_BY_NOBODY["DeviceConnectionInfos"]:
    _info["connectedUserIds"] = []
del _info


class HolderArrivingLaterTests(unittest.TestCase):
    """A holder who first appears AFTER login still gets a name.

    _ensure_users was written when DeviceConnectionInfos was a login-time
    snapshot nothing ever refreshed, so "which ids need a name" really was
    fixed for the session. _refresh_connections then made connectedUserIds
    live (CONNECTION_INFO_TTL) without the name cache following, and an id
    first seen by a later refresh was never asked about -- it kept its raw id
    ("user 366823") for the whole life of the session, which for the daemon is
    as long as the tunnel.
    """

    JAN_ARRIVES = [
        {"deviceId": 1, "vpnIp": None, "connectionStatus": 3, "connectedUserIds": []},
        {"deviceId": 2, "vpnIp": None, "connectionStatus": 3, "connectedUserIds": [58204]},
    ]

    def _backend_where_jan_connects_after_login(self, **kwargs):
        now = [1000.0]
        backend, api = make_user_backend(
            response=STARTUP_HELD_BY_NOBODY, clock=lambda: now[0],
            connections_response=self.JAN_ARRIVES,
            user_infos=[{"id": 58204, "userName": "jpeeters", "fullName": "Jan Peeters"}],
            **kwargs)
        backend.login("Acme", "bob", "hunter2")
        now[0] += CONNECTION_INFO_TTL + 0.5   # the refresh that brings Jan in
        return backend, api

    def test_a_holder_seen_first_by_a_refresh_is_named(self):
        backend, _api = self._backend_where_jan_connects_after_login()
        row = [r for r in backend.fleet() if r["id"] == 2][0]
        holder = {h["id"]: h for h in row["connectedUsers"]}[58204]
        self.assertEqual(holder["name"], "Jan Peeters")

    def test_an_id_already_resolved_is_never_asked_about_twice(self):
        backend, api = self._backend_where_jan_connects_after_login()
        backend.fleet()
        asked = len(api.calls)
        backend.fleet()
        backend.fleet()
        self.assertEqual(len(api.calls), asked,
                         "a holder whose name is already known must not be re-requested")

    def test_an_id_getInfos_will_not_name_is_asked_about_once_and_no_more(self):
        # 58204 is a holder Talk2M refuses to name here. Asking again on every
        # fleet() call for as long as they hold the device is exactly the
        # hammering _refresh_connections/_fetch_firmware already refuse to do.
        backend, api = self._backend_where_jan_connects_after_login(fail=True)
        backend.fleet()
        backend.fleet()
        backend.fleet()
        self.assertEqual(len(api.calls), 1)
        row = [r for r in backend.fleet() if r["id"] == 2][0]
        holder = {h["id"]: h for h in row["connectedUsers"]}[58204]
        self.assertIsNone(holder["name"], "never a guess, and never a blank -- the id stands")
        self.assertEqual(holder["id"], 58204)


class LogFakeApi(FakeApi):
    """FakeApi plus Device.getLogLines / Device.addLogLine / Informations.getLogCategoryList.

    Same convention as FirmwareFakeApi above: `api()` returns self, `_call(fn,
    *args)` just runs it, and every call is appended to self.calls as a
    (method name, *args) tuple -- which is what the addLogLine tests assert
    against exactly, because that one is the only write this project makes.
    """

    def __init__(self, response=None, block=None, categories=None,
                 fail_lines=False, fail_add=False, fail_categories=False):
        super().__init__(response)
        self.block = block if block is not None else {
            "startIndex": "10", "endIndex": "12", "moreData": False,
            "message": "", "code": 0,
            "lines": ["2026-09-05T09:12:44 USERLOG:DEV1:USR77:LOG>swapped the PLC battery"],
        }
        self.categories = categories if categories is not None else ["USERLOG", "ADMINLOG"]
        self.fail_lines = fail_lines
        self.fail_add = fail_add
        self.fail_categories = fail_categories
        self.calls = []

    def api(self, remote_class):
        assert remote_class in ("Device", "Informations"), remote_class
        return self

    @staticmethod
    def _call(fn, *args):
        return fn(*args)

    def find_device(self, name_or_id):
        for device in self.startup.get("deviceInfos") or []:
            if str(device["id"]) == str(name_or_id) or device["name"] == name_or_id:
                return device
        raise Talk2MError("no device named %r" % (name_or_id,))

    # -- the two Device calls

    def getLogLines(self, token, device_list, categories, from_index, count):
        self.calls.append(("getLogLines", token, list(device_list), list(categories),
                           from_index, count))
        if self.fail_lines:
            raise Talk2MError("Access denied.", fault=Fault(1002, "AccessDenied",
                                                            "Access denied.", "", ""))
        return self.block

    def addLogLine(self, token, device_id, categories, message):
        self.calls.append(("addLogLine", token, device_id, list(categories), message))
        if self.fail_add:
            raise Talk2MError("Access denied.", fault=Fault(1002, "AccessDenied",
                                                            "Access denied.", "", ""))

    # -- Informations

    def getLogCategoryList(self):
        self.calls.append(("getLogCategoryList",))
        if self.fail_categories:
            raise Talk2MError("Access denied.")
        return self.categories

    # -- helpers for the assertions

    def named(self, name):
        return [call for call in self.calls if call[0] == name]


def make_log_backend(**kwargs):
    api = LogFakeApi(**kwargs)
    backend = DirectBackend(api_factory=lambda server: api,
                            session_factory=lambda the_api, on_event: FakeSession(the_api, on_event))
    backend.login("Acme", "bob", "hunter2")
    return backend, api


class DeviceLogReadTests(unittest.TestCase):
    def test_it_asks_for_the_most_recent_lines_of_exactly_one_device(self):
        # eCatcher's own call (src/ecatcher Ewon.getEwonLog): a device LIST with
        # one id in it, no category filter, an empty fromIndex, and a NEGATIVE
        # count, which is what "the last N lines" means to this API.
        backend, api = make_log_backend()
        backend.device_log(1)
        self.assertEqual(api.named("getLogLines"),
                         [("getLogLines", "tok", [1], [], "", -50)])

    def test_the_limit_is_the_number_of_lines_asked_for(self):
        backend, api = make_log_backend()
        backend.device_log(1, limit=10)
        self.assertEqual(api.named("getLogLines")[0][-1], -10)

    def test_a_limit_can_never_flip_the_walk_forwards(self):
        # A negative or zero limit arriving from a socket frame must still mean
        # "the most recent N", never a forward walk from the start of the log.
        backend, api = make_log_backend()
        backend.device_log(1, limit=-25)
        backend.device_log(1, limit=0)
        self.assertEqual([call[-1] for call in api.named("getLogLines")], [-25, -1])

    def test_a_device_name_is_resolved_to_its_id(self):
        backend, api = make_log_backend()
        backend.device_log("PUMP-7")
        self.assertEqual(api.named("getLogLines")[0][2], [2])

    def test_an_unknown_device_never_reaches_the_api(self):
        backend, api = make_log_backend()
        with self.assertRaises(Talk2MError):
            backend.device_log("NO-SUCH-SITE")
        self.assertEqual(api.calls, [])

    def test_the_block_comes_back_with_one_stable_shape(self):
        backend, _api = make_log_backend()
        got = backend.device_log(1)
        self.assertEqual(sorted(got), ["code", "deviceId", "endIndex", "lines",
                                       "message", "moreData", "rawLines", "startIndex"])
        self.assertEqual(got["deviceId"], 1)
        self.assertEqual(got["lines"], [
            "2026-09-05T09:12:44 USERLOG:DEV1:USR77:LOG>swapped the PLC battery"])
        self.assertEqual(got["rawLines"], got["lines"])
        self.assertIs(got["moreData"], False)

    def test_a_block_talk2m_has_never_been_observed_to_send_still_has_the_shape(self):
        # Same rule as _last_seen/_connected_users: an upstream surprise degrades
        # to an empty reading, it does not take the call down.
        backend, _api = make_log_backend(block={"lines": None})
        got = backend.device_log(1)
        self.assertEqual(got["lines"], [])
        self.assertEqual(got["startIndex"], "")
        self.assertEqual(got["code"], 0)

    def test_a_role_denied_read_leaves_the_fleet_and_the_tunnel_alone(self):
        # These calls may well be role-gated on this account (several dump calls
        # already are). A refusal is a refusal for the log, nothing else.
        backend, _api = make_log_backend(fail_lines=True)
        with self.assertRaises(Talk2MError):
            backend.device_log(1)
        self.assertEqual(len(backend.fleet()), 2)
        self.assertEqual(backend.status()["state"], "idle")

    def test_reading_the_log_before_login_is_refused(self):
        api = LogFakeApi()
        backend = DirectBackend(api_factory=lambda server: api)
        with self.assertRaises(Talk2MError):
            backend.device_log(1)
        self.assertEqual(api.calls, [])


class DeviceLogWriteTests(unittest.TestCase):
    """The one write this project makes. Every assertion here is exact."""

    def test_the_write_reaches_the_api_with_exactly_these_arguments(self):
        backend, api = make_log_backend()
        backend.add_device_log(1, "replaced the PLC battery", categories=["USERLOG"])
        self.assertEqual(api.calls,
                         [("addLogLine", "tok", 1, ["USERLOG"], "replaced the PLC battery")])

    def test_it_writes_exactly_once(self):
        backend, api = make_log_backend()
        backend.add_device_log(1, "one note")
        self.assertEqual(len(api.named("addLogLine")), 1)

    def test_no_category_defaults_to_userlog(self):
        # This used to be "no categories reaches addLogLine as []" -- that WAS
        # the bug this task fixes: Talk2M answers a category-less write by
        # filing it as INFO and base64-encoding the message (observed on the
        # account; see decode_log_line()'s own note). eCatcher itself never
        # sends an empty categoryList either -- LeaveAMessagePanel.menuElements
        # always offers "to users" (USERLOG) first -- so this project now
        # matches that rather than sending nothing.
        backend, api = make_log_backend()
        backend.add_device_log(1, "one note")
        self.assertEqual(api.named("addLogLine")[0][3], ["USERLOG"])

    def test_an_explicit_category_always_overrides_the_default(self):
        backend, api = make_log_backend()
        backend.add_device_log(1, "one note", categories=["ADMINLOG"])
        self.assertEqual(api.named("addLogLine")[0][3], ["ADMINLOG"])

    def test_the_default_is_confirmed_against_the_account_s_own_categories(self):
        # "Verify... where you reasonably can": when this session already knows
        # (or can cheaply learn) the account's own category list and USERLOG is
        # not on it, prefer whichever of USERLOG/OPERATORLOG/ADMINLOG the
        # account actually names, in that order -- still never refusing.
        backend, api = make_log_backend(categories=["OPERATORLOG", "ADMINLOG"])
        backend.add_device_log(1, "one note")
        self.assertEqual(api.named("addLogLine")[0][3], ["OPERATORLOG"])
        self.assertEqual(api.named("getLogCategoryList"), [("getLogCategoryList",)])

    def test_a_default_is_never_refused_for_not_being_on_the_account_s_list(self):
        # Talk2M's own category list is role-gated (see _fetch_log_categories)
        # and degrades to [] on any failure -- indistinguishable here from an
        # account that genuinely defines nothing. Either way, the write must
        # still happen: a refusal that loses someone's typed note is worse
        # than an unexpected category string.
        backend, api = make_log_backend(fail_categories=True)
        result = backend.add_device_log(1, "one note")
        self.assertTrue(result["written"])
        self.assertEqual(api.named("addLogLine")[0][3], ["USERLOG"])

    def test_the_default_is_not_fetched_when_a_category_was_named(self):
        # No point spending a getLogCategoryList round trip confirming a
        # default this call is never going to use.
        backend, api = make_log_backend()
        backend.add_device_log(1, "one note", categories=["ADMINLOG"])
        self.assertEqual(api.named("getLogCategoryList"), [])

    def test_an_empty_message_writes_nothing_at_all(self):
        backend, api = make_log_backend()
        for message in ("", "   ", "\n\t ", None):
            result = backend.add_device_log(1, message)
            self.assertFalse(result["written"], "%r was written" % (message,))
        self.assertEqual(api.calls, [], "an empty note reached Talk2M")

    def test_a_message_that_is_not_text_writes_nothing(self):
        # A crafted socket frame can carry any JSON value here; none of them are
        # a maintenance note, and none of them get coerced into one.
        backend, api = make_log_backend()
        for message in (42, ["a"], {"a": 1}, True):
            self.assertFalse(backend.add_device_log(1, message)["written"])
        self.assertEqual(api.calls, [])

    def test_the_message_written_is_the_stripped_one(self):
        backend, api = make_log_backend()
        result = backend.add_device_log(1, "  replaced the PLC battery \n")
        self.assertEqual(api.named("addLogLine")[0][4], "replaced the PLC battery")
        self.assertEqual(result["message"], "replaced the PLC battery")

    def test_the_result_says_what_was_written_and_where(self):
        backend, _api = make_log_backend()
        result = backend.add_device_log("PUMP-7", "checked the seals", categories=["ADMINLOG"])
        self.assertEqual(result, {"written": True, "deviceId": 2,
                                  "message": "checked the seals",
                                  "categories": ["ADMINLOG"]})

    def test_a_not_written_result_has_the_same_keys(self):
        backend, _api = make_log_backend()
        self.assertEqual(sorted(backend.add_device_log(1, "  ")),
                         sorted(backend.add_device_log(1, "real")))

    def test_categories_that_are_not_text_are_dropped(self):
        backend, api = make_log_backend()
        backend.add_device_log(1, "note", categories=["USERLOG", 7, None, "  ", " ADMINLOG "])
        self.assertEqual(api.named("addLogLine")[0][3], ["USERLOG", "ADMINLOG"])

    def test_an_unknown_device_is_never_written_to(self):
        backend, api = make_log_backend()
        with self.assertRaises(Talk2MError):
            backend.add_device_log("NO-SUCH-SITE", "note")
        self.assertEqual(api.calls, [])

    def test_writing_before_login_is_refused_without_a_call(self):
        api = LogFakeApi()
        backend = DirectBackend(api_factory=lambda server: api)
        with self.assertRaises(Talk2MError):
            backend.add_device_log(1, "note")
        self.assertEqual(api.calls, [])

    def test_a_refused_write_does_not_retry(self):
        # A retry loop is how one note becomes two on a log nothing can delete.
        backend, api = make_log_backend(fail_add=True)
        with self.assertRaises(Talk2MError):
            backend.add_device_log(1, "note")
        self.assertEqual(len(api.named("addLogLine")), 1)

    def test_a_refused_write_leaves_the_fleet_and_the_tunnel_alone(self):
        backend, _api = make_log_backend(fail_add=True)
        with self.assertRaises(Talk2MError):
            backend.add_device_log(1, "note")
        self.assertEqual(len(backend.fleet()), 2)
        self.assertEqual(backend.status()["state"], "idle")

    def test_addLogLine_is_the_only_api_call_in_this_module_that_writes(self):
        # The source-level companion to the upgradeFirmware guard above.
        # addLogLine is the ONE documented exception to CLAUDE.md's "only ever
        # call the getters"; every other Talk2M call this module makes has to
        # stay a getter, so the whole set is pinned rather than a blacklist of
        # the write names somebody happened to think of.
        import inspect
        import re
        from catchfree import backend as backend_module
        found = set(re.findall(r'api\(["\'](\w+)["\']\)\.(\w+)',
                               inspect.getsource(backend_module)))
        self.assertEqual(found, {
            ("Firmwares", "getDevicesFirmwareInformationAndFleetDescription"),
            ("Firmwares", "getFirmwaresInformation"),
            ("Informations", "getLogCategoryList"),
            ("Device", "getLogLines"),
            ("Device", "addLogLine"),
            ("User", "getInfos"),
        })


class LogCategoryTests(unittest.TestCase):
    def test_the_account_is_asked_for_its_own_categories(self):
        backend, api = make_log_backend(categories=["USERLOG", "OPERATORLOG"])
        self.assertEqual(backend.log_categories(), ["USERLOG", "OPERATORLOG"])
        self.assertEqual(api.named("getLogCategoryList"), [("getLogCategoryList",)])

    def test_it_is_fetched_once_and_cached_for_the_session(self):
        backend, api = make_log_backend()
        backend.log_categories()
        backend.log_categories()
        backend.log_categories()
        self.assertEqual(len(api.named("getLogCategoryList")), 1)

    def test_the_cache_is_dropped_on_logout(self):
        backend, api = make_log_backend()
        backend.log_categories()
        backend.logout()
        backend.login("Acme", "bob", "hunter2")
        backend.log_categories()
        self.assertEqual(len(api.named("getLogCategoryList")), 2,
                         "logging back in must re-fetch, not reuse a stale cache")

    def test_a_role_denied_category_list_degrades_to_empty_and_is_not_retried(self):
        # Same contract as _fetch_firmware: a fleet-wide, role-gated read that
        # fails must not raise into a caller and must not be re-attempted on
        # every render.
        backend, api = make_log_backend(fail_categories=True)
        self.assertEqual(backend.log_categories(), [])
        self.assertEqual(backend.log_categories(), [])
        self.assertEqual(len(api.named("getLogCategoryList")), 1)

    def test_a_shape_talk2m_has_never_been_observed_to_send_degrades_to_empty(self):
        backend, _api = make_log_backend(categories="not-a-list")
        self.assertEqual(backend.log_categories(), [])

    def test_the_categories_before_login_are_refused(self):
        api = LogFakeApi()
        backend = DirectBackend(api_factory=lambda server: api)
        with self.assertRaises(Talk2MError):
            backend.log_categories()
        self.assertEqual(api.calls, [])


class DefaultLogCategoryTests(unittest.TestCase):
    """default_log_category() in isolation -- the pure function DirectBackend
    and FakeBackend both defer to when a write names no category of its own.
    """

    def test_with_nothing_known_it_is_userlog(self):
        # eCatcher's own compose dialog offers this one unconditionally, never
        # consulting the account's category list either -- see
        # DEFAULT_LOG_CATEGORY's docstring.
        self.assertEqual(default_log_category(), ["USERLOG"])
        self.assertEqual(default_log_category(None), ["USERLOG"])
        self.assertEqual(default_log_category([]), ["USERLOG"])

    def test_userlog_is_preferred_when_the_account_confirms_it(self):
        self.assertEqual(default_log_category(["USERLOG", "OPERATORLOG"]), ["USERLOG"])

    def test_the_next_preference_is_used_when_userlog_is_not_listed(self):
        self.assertEqual(default_log_category(["OPERATORLOG", "ADMINLOG"]), ["OPERATORLOG"])
        self.assertEqual(default_log_category(["ADMINLOG"]), ["ADMINLOG"])

    def test_none_of_the_human_categories_listed_still_falls_back_to_userlog(self):
        # Never refuses, and never invents something not even in the
        # USERLOG/OPERATORLOG/ADMINLOG set eCatcher itself offers.
        self.assertEqual(default_log_category(["EWONSTATUS", "USER_EWON_CONNECTION"]),
                         ["USERLOG"])


class LogLineDecodeTests(unittest.TestCase):
    """decode_log_line() / log_block(): reading back what Talk2M base64-mangled.

    "VGVzdA==" is the exact payload observed on the account this task fixes
    (see FAKE_DEVICE_LOG's own comment in backend.py); the others here are
    deliberately constructed to walk each gate _decode_log_payload applies,
    one at a time, rather than trusting the first example that happens to work.
    """

    def test_a_base64_payload_decodes(self):
        line = "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:VGVzdA=="
        self.assertEqual(decode_log_line(line),
                         "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:Test")

    def test_a_normal_log_line_is_left_alone(self):
        line = "2026-08-19T09:12:44 USERLOG:DEV1:USR77:LOG>swapped the PLC battery"
        self.assertEqual(decode_log_line(line), line)

    def test_a_plain_line_that_looks_base64_shaped_is_left_alone(self):
        # "ABCD1234" is valid base64 alphabet, valid length/padding, and
        # round-trips through decode/re-encode -- structurally indistinguishable
        # from real base64 -- but decodes to bytes that are not valid UTF-8, so
        # it must never be rewritten. A serial number or a device id landing as
        # the last field of a line is exactly this shape.
        line = "2026-01-01T00:00:00 CATEGORY:DEV1:ABCD1234"
        self.assertEqual(decode_log_line(line), line)

    def test_a_payload_that_decodes_to_non_sensible_bytes_is_left_alone(self):
        # "AQIDBAUG" decodes cleanly AND is valid UTF-8 (six C0 control
        # points), which the utf-8-validity check alone would accept -- this
        # is what the separate "sensible text" (printability) gate exists to
        # catch: a message nobody could have typed.
        line = "2026-01-01T00:00:00 CATEGORY:DEV1:AQIDBAUG"
        self.assertEqual(decode_log_line(line), line)

    def test_a_line_with_no_colon_at_all_is_left_alone(self):
        self.assertEqual(decode_log_line("just some text"), "just some text")

    def test_a_non_string_line_is_returned_as_is(self):
        # Defensive only -- getLogLines already filters to strings (see
        # log_block) -- but decode_log_line must not be the thing that raises
        # if that ever stops being true.
        self.assertEqual(decode_log_line(None), None)
        self.assertEqual(decode_log_line(42), 42)

    def test_log_block_decodes_lines_but_keeps_the_raw_ones_too(self):
        raw = "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:VGVzdA=="
        block = log_block(5, {"lines": [raw], "code": 0, "moreData": False,
                              "startIndex": "0", "endIndex": "1", "message": ""})
        self.assertEqual(block["rawLines"], [raw])
        self.assertEqual(block["lines"],
                         ["2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:Test"])

    def test_log_block_leaves_ordinary_lines_identical_in_both(self):
        line = "2026-08-19T09:12:44 USERLOG:DEV1:USR77:LOG>swapped the PLC battery"
        block = log_block(1, {"lines": [line], "code": 0})
        self.assertEqual(block["lines"], block["rawLines"])


if __name__ == "__main__":
    unittest.main()

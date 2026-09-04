import copy
import unittest

from catchfree.backend import DirectBackend, LoginResult, fleet_rows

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
    def __init__(self, response=None):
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


def make_backend(response=None):
    api = FakeApi(response)
    sessions = []

    def session_factory(the_api, on_event):
        session = FakeSession(the_api, on_event)
        sessions.append(session)
        return session

    backend = DirectBackend(api_factory=lambda server: api, session_factory=session_factory)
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


if __name__ == "__main__":
    unittest.main()

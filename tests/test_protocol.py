import contextlib
import io
import unittest
import xmlrpc.client

from catchfree.errors import Talk2MError
from catchfree.protocol import ECATCHER_CLIENT_ID, Talk2M


class FakeMethod:
    def __init__(self, proxy, name):
        self.proxy = proxy
        self.name = name

    def __call__(self, *args):
        self.proxy.calls.append((self.name, args))
        result = self.proxy.responses.get(self.name)
        if isinstance(result, Exception):
            raise result
        return result


class FakeNamespace:
    def __init__(self, proxy, remote_class):
        self.proxy = proxy
        self.remote_class = remote_class

    def __getattr__(self, method):
        return FakeMethod(self.proxy, "%s.%s" % (self.remote_class, method))


class FakeProxy:
    """Stands in for xmlrpc.client.ServerProxy and records what was called."""

    def __init__(self, url, calls, responses):
        self.url = url
        self.calls = calls
        self.responses = responses

    def __getattr__(self, remote_class):
        return FakeNamespace(self, remote_class)


def make_api(responses=None):
    calls = []
    urls = []
    responses = responses or {}

    def factory(url):
        urls.append(url)
        return FakeProxy(url, calls, responses)

    api = Talk2M(server="example.test", proxy_factory=factory)
    return api, calls, urls


STARTUP = {
    "token": "tok-1",
    "loggedUserInfo": {"id": 77},
    "accountPublicInfo": {"name": "Acme"},
    "deviceInfos": [
        {"id": 1, "name": "MACHINE-042", "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0"},
        {"id": 2, "name": "PUMP-7", "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0"},
    ],
}


class ModuleRoutingTests(unittest.TestCase):
    def test_connection_is_served_by_the_connections_module(self):
        # The URL segment and the remote class differ -- CLAUDE.md trap 4.
        api, calls, urls = make_api({"Connection.getCertificate": {"ca": "x"}})
        api.token = "tok"
        api.certificate()
        self.assertEqual(urls, ["https://example.test/clientServices/Connections/index.php"])
        self.assertEqual(calls[0][0], "Connection.getCertificate")

    def test_servers_is_served_by_the_session_module(self):
        api, _calls, urls = make_api({"Servers.getMyLocation": {}})
        api.api("Servers").getMyLocation()
        self.assertEqual(urls, ["https://example.test/clientServices/Session/index.php"])

    def test_unknown_remote_class_is_refused(self):
        api, _calls, _urls = make_api()
        with self.assertRaises(Talk2MError):
            api.api("NoSuchThing")

    def test_proxies_are_reused_per_url_module(self):
        api, _calls, urls = make_api({"Device.getServiceInfos": [], "DevicePool.getList": []})
        api.api("Device").getServiceInfos("t", [])
        api.api("DevicePool").getList("t")
        self.assertEqual(len(urls), 1)


class LoginTests(unittest.TestCase):
    def test_uses_the_two_step_call_with_the_hardcoded_application_id(self):
        api, calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": STARTUP})
        api.login("bob", "hunter2", "Acme")
        name, args = calls[0]
        # CLAUDE.md traps 2 and 3: the two-step call, and the application id.
        self.assertEqual(name, "Session.startAndGetInfoWithSecondStep")
        self.assertEqual(args[0]["username"], "bob")
        self.assertEqual(args[0]["accountName"], "Acme")
        self.assertEqual(args[0]["smsCode"], "")
        self.assertEqual(args[1], {"uniqueID": ECATCHER_CLIENT_ID})
        self.assertFalse(args[2]["rememberThisComputer"])
        self.assertEqual(api.token, "tok-1")
        self.assertEqual(api.user_id, 77)

    def test_two_step_challenge_returns_instead_of_raising(self):
        challenge = {"twoStepAuthenticationInfo": {"remainingAttemptCount": 2,
                                                   "primaryPhoneNumberTail": "42"}}
        api, _calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": challenge})
        info = api.login("bob", "hunter2", "Acme")
        self.assertIn("twoStepAuthenticationInfo", info)
        self.assertIsNone(api.token)
        self.assertIsNone(api.startup)

    def test_sms_code_is_passed_through(self):
        api, calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": STARTUP})
        api.login("bob", "hunter2", "Acme", sms_code="123456", send_sms=True)
        self.assertEqual(calls[0][1][0]["smsCode"], "123456")
        self.assertTrue(calls[0][1][2]["sendSmsToPrimaryPhone"])

    def test_user_id_comes_from_logged_user_info_id_not_a_second_source(self):
        # LoginResult.user_id (see backend.py) and Talk2M.user_id both trace
        # back to exactly StartupInfo.loggedUserInfo.id -- there is no second,
        # independent source of "who am I" anywhere in this client (this is
        # also how backend.py resolves connectedUsers' own "isMe").
        startup = dict(STARTUP, loggedUserInfo={"id": 99012, "userName": "someone"})
        api, _calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": startup})
        api.login("bob", "hunter2", "Acme")
        self.assertEqual(api.user_id, 99012)

    def test_faults_become_translated_catchfree_errors(self):
        fault = xmlrpc.client.Fault(1050, "Incorrect Login")
        api, _calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": fault})
        with self.assertRaises(Talk2MError) as caught:
            api.login("bob", "wrong", "Acme")
        self.assertEqual(caught.exception.fault.name, "InvalidCredentials")
        self.assertIn("Incorrect account", str(caught.exception))


class FindDeviceTests(unittest.TestCase):
    def setUp(self):
        self.api, _calls, _urls = make_api({"Session.startAndGetInfoWithSecondStep": STARTUP})
        self.api.login("bob", "hunter2", "Acme")

    def test_by_name(self):
        self.assertEqual(self.api.find_device("MACHINE-042")["id"], 1)

    def test_by_id_as_string_or_int(self):
        self.assertEqual(self.api.find_device("2")["name"], "PUMP-7")
        self.assertEqual(self.api.find_device(2)["name"], "PUMP-7")

    def test_unknown_device_names_the_account(self):
        with self.assertRaises(Talk2MError) as caught:
            self.api.find_device("NOPE")
        self.assertIn("Acme", str(caught.exception))


class DeviceConnectionInfosTests(unittest.TestCase):
    """Talk2M.device_connection_infos: the batched getter fleet()'s refresh
    (backend.py's DirectBackend._refresh_connections) is built on.
    """

    def test_served_by_the_connections_module_with_the_token_and_a_plain_id_list(self):
        # Same routing trap as certificate() above (CLAUDE.md trap 4): the
        # Connections/index.php URL module, "Connection" remote class.
        api, calls, urls = make_api({"Connection.getDeviceConnectionInfos": []})
        api.token = "tok"
        api.device_connection_infos([1, 2, 3])
        self.assertEqual(urls, ["https://example.test/clientServices/Connections/index.php"])
        self.assertEqual(calls[0], ("Connection.getDeviceConnectionInfos", ("tok", [1, 2, 3])))

    def test_accepts_any_iterable_of_ids_not_just_a_list(self):
        api, calls, _urls = make_api({"Connection.getDeviceConnectionInfos": []})
        api.token = "tok"
        api.device_connection_infos((4, 5))
        self.assertEqual(calls[0][1][1], [4, 5])

    def test_the_raw_answer_passes_through_unchanged(self):
        answer = [{"deviceId": 1, "vpnIp": "10.0.0.5", "connectionStatus": 3}]
        api, _calls, _urls = make_api({"Connection.getDeviceConnectionInfos": answer})
        api.token = "tok"
        self.assertEqual(api.device_connection_infos([1]), answer)

    def test_a_fault_becomes_a_translated_catchfree_error(self):
        import xmlrpc.client as xmlrpc_client
        fault = xmlrpc_client.Fault(1002, "Access denied.")
        api, _calls, _urls = make_api({"Connection.getDeviceConnectionInfos": fault})
        api.token = "tok"
        with self.assertRaises(Talk2MError):
            api.device_connection_infos([1])


class LogoutTests(unittest.TestCase):
    def test_clears_the_token_even_if_stop_faults(self):
        fault = xmlrpc.client.Fault(1051, "SessionExpired")
        api, _calls, _urls = make_api({"Session.stop": fault})
        api.token = "tok-1"
        api.logout()
        self.assertIsNone(api.token)

    def test_is_a_no_op_without_a_token(self):
        api, calls, _urls = make_api()
        api.logout()
        self.assertEqual(calls, [])

    def test_expected_fault_is_swallowed_silently(self):
        fault = xmlrpc.client.Fault(1051, "biz.ewon.talk2m.exception.SessionExpired: expired")
        api, _calls, _urls = make_api({"Session.stop": fault})
        api.token = "tok-1"
        stderr_capture = io.StringIO()
        with contextlib.redirect_stderr(stderr_capture):
            api.logout()
        self.assertIsNone(api.token)
        self.assertEqual(stderr_capture.getvalue(), "")

    def test_survives_a_transport_error(self):
        # _call only wraps xmlrpc.client.Fault -- an OSError from a broken
        # transport arrives here raw, and logout runs from main's finally:,
        # where raising would turn an already-successful command into a
        # traceback.
        api, _calls, _urls = make_api({"Session.stop": OSError("connection reset by peer")})
        api.token = "tok-1"
        stderr_capture = io.StringIO()
        with contextlib.redirect_stderr(stderr_capture):
            api.logout()
        self.assertIsNone(api.token)
        self.assertIn("warning", stderr_capture.getvalue())

    def test_unexpected_fault_warns_but_does_not_raise(self):
        fault = xmlrpc.client.Fault(1004, "biz.ewon.talk2m.exception.InvalidClientInterfaceVersion: nope")
        api, _calls, _urls = make_api({"Session.stop": fault})
        api.token = "tok-1"
        stderr_capture = io.StringIO()
        with contextlib.redirect_stderr(stderr_capture):
            api.logout()
        self.assertIsNone(api.token)
        stderr = stderr_capture.getvalue()
        self.assertIn("warning", stderr)
        self.assertIn("logout failed", stderr)


if __name__ == "__main__":
    unittest.main()

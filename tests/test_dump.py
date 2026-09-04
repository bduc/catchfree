import unittest

from catchfree.dump import collect

CERT = {"ca": "CA-PEM", "cert": "CERT-PEM", "pvk": "-----BEGIN PRIVATE KEY-----"}
TOKEN = "tok-live-session-secret"


class FakeNamespace:
    def __init__(self, failures):
        self.failures = failures

    def __getattr__(self, method):
        if method in self.failures:
            def boom(*args):
                raise RuntimeError(self.failures[method])
            return boom

        def ok(*args):
            return {"method": method}
        return ok


class FakeApi:
    def __init__(self, failures=None):
        self.failures = failures or {}
        self.server = "example.test"
        self.token = TOKEN
        self.user_id = 77
        self.startup = {
            "token": TOKEN,
            "userCertificate": CERT,
            "loggedUserInfo": {"id": 77},
            "deviceInfos": [{"id": 1, "name": "MACHINE-042"}],
            "DeviceConnectionInfos": [{"deviceId": 1, "vpnIp": "10.0.0.5",
                                       "connectionStatus": 3}],
        }

    def api(self, remote_class):
        return FakeNamespace(self.failures)

    @staticmethod
    def _call(fn, *args):
        return fn(*args)


class RedactionTests(unittest.TestCase):
    def test_the_private_key_never_reaches_the_output(self):
        out = collect(FakeApi(), account="Acme", user="bob")
        blob = repr(out)
        self.assertNotIn("BEGIN PRIVATE KEY", blob)
        self.assertNotIn("CERT-PEM", blob)
        self.assertIn("_redacted", out["session"]["userCertificate"])

    def test_the_original_startup_dict_is_not_mutated(self):
        api = FakeApi()
        collect(api, account="Acme", user="bob")
        self.assertEqual(api.startup["userCertificate"], CERT)

    def test_the_session_token_never_reaches_the_output(self):
        out = collect(FakeApi(), account="Acme", user="bob")
        blob = repr(out)
        self.assertNotIn(TOKEN, blob)
        self.assertIn("_redacted", out["session"]["token"])


class CollectionTests(unittest.TestCase):
    def test_connection_info_is_attached_to_each_device(self):
        out = collect(FakeApi(), account="Acme", user="bob")
        self.assertEqual(out["devices"][0]["connection"]["vpnIp"], "10.0.0.5")

    def test_meta_describes_the_run(self):
        out = collect(FakeApi(), account="Acme", user="bob")
        self.assertEqual(out["meta"]["account"], "Acme")
        self.assertEqual(out["meta"]["deviceCount"], 1)
        self.assertIn("generated", out["meta"])

    def test_a_role_gated_call_is_recorded_not_fatal(self):
        # Most account-level calls fault for a plain user; a partial dump beats
        # an exception.
        out = collect(FakeApi(failures={"getInfo": "AccessDenied"}), account="Acme", user="bob")
        self.assertIn("_error", out["accountDetail"]["info"])
        self.assertIn("AccessDenied", out["accountDetail"]["info"]["_error"])
        self.assertNotIn("_error", out["accountDetail"]["publicInfo"])

    def test_per_device_calls_are_opt_in(self):
        plain = collect(FakeApi(), account="Acme", user="bob")
        self.assertNotIn("detail", plain["devices"][0])
        full = collect(FakeApi(), account="Acme", user="bob", full=True)
        self.assertIn("vpnEndpoints", full["devices"][0]["detail"])

    def test_ewon_configuration_needs_both_flags(self):
        full = collect(FakeApi(), account="Acme", user="bob", full=True)
        self.assertNotIn("ewonConfiguration", full["devices"][0]["detail"])
        both = collect(FakeApi(), account="Acme", user="bob", full=True, include_config=True)
        self.assertIn("ewonConfiguration", both["devices"][0]["detail"])


if __name__ == "__main__":
    unittest.main()

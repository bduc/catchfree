import unittest

from catchfree.errors import Fault, Talk2MError, describe_fault


class DescribeFaultTests(unittest.TestCase):
    def test_java_class_name_wins_over_code(self):
        fault = describe_fault(
            1100, "biz.ewon.talk2m.exception.EwonOffline: device is not reachable"
        )
        self.assertEqual(fault.name, "EwonOffline")
        self.assertEqual(fault.message, "The Ewon is offline.")
        self.assertIn("powered on", fault.hint)

    def test_falls_back_to_the_numeric_code(self):
        # Talk2M answers 1050 with a bare "Incorrect Login", no class name.
        fault = describe_fault(1050, "Incorrect Login")
        self.assertEqual(fault.name, "InvalidCredentials")
        self.assertEqual(fault.message, "Incorrect account, user or password.")

    def test_bare_known_name_without_a_package(self):
        fault = describe_fault(None, "MaximumNumberOfConnectedUserReached")
        self.assertEqual(fault.name, "MaximumNumberOfConnectedUserReached")
        self.assertIn("one device per user", fault.hint)

    def test_prose_is_not_mistaken_for_a_class_name(self):
        # "Incorrect" is capitalised and would parse as a class name without a guard.
        fault = describe_fault(None, "Incorrect Login")
        self.assertEqual(fault.name, "Unknown")

    def test_unknown_fault_keeps_the_raw_text(self):
        fault = describe_fault(9999, "kaboom")
        self.assertEqual(fault.name, "Unknown")
        self.assertIn("kaboom", fault.message)
        self.assertEqual(fault.raw, "kaboom")

    def test_session_expiry_is_actionable(self):
        fault = describe_fault(1051, "biz.ewon.talk2m.exception.SessionExpired: expired")
        self.assertEqual(fault.message, "Session expired, log in again.")


class Talk2MErrorTests(unittest.TestCase):
    def test_carries_the_fault(self):
        fault = describe_fault(1051, "SessionExpired")
        error = Talk2MError(fault.message, fault=fault)
        self.assertEqual(str(error), "Session expired, log in again.")
        self.assertIs(error.fault, fault)

    def test_fault_is_optional(self):
        self.assertIsNone(Talk2MError("plain").fault)


if __name__ == "__main__":
    unittest.main()

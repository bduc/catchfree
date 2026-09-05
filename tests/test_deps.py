"""catchfree/deps.py: the requirement/report shape shared by every optional
front-end's --check flag.

Pure data shuffling, no probes of its own -- those live next to whatever they
are actually checking (catchfree/gui/app.py today). This file only has to
prove the shape holds together.
"""

import unittest

from catchfree import deps


class RequirementTests(unittest.TestCase):
    def test_shape(self):
        req = deps.requirement("thing", True, "fix it")
        self.assertEqual(req, {"name": "thing", "ok": True, "fix": "fix it"})


class FormatReportTests(unittest.TestCase):
    def test_all_ok_is_reported_ok(self):
        ok, text = deps.format_report([deps.requirement("a", True, ""),
                                       deps.requirement("b", True, "")])
        self.assertTrue(ok)
        self.assertIn("ready", text)
        self.assertNotIn("fix:", text)

    def test_one_missing_is_reported_not_ok(self):
        ok, text = deps.format_report([deps.requirement("a", True, ""),
                                       deps.requirement("b", False, "apt install b")])
        self.assertFalse(ok)
        self.assertIn("MISSING", text)
        self.assertIn("apt install b", text)
        # The satisfied one is still listed -- a --check report names
        # everything, not only the failures, so a bug report pastes the
        # whole picture.
        self.assertIn("a", text)

    def test_empty_report_is_vacuously_ok(self):
        ok, text = deps.format_report([])
        self.assertTrue(ok)


class ExplainMissingTests(unittest.TestCase):
    def test_none_missing_is_none(self):
        self.assertIsNone(deps.explain_missing([deps.requirement("a", True, "")]))

    def test_names_only_the_missing_ones_and_their_fix(self):
        text = deps.explain_missing([
            deps.requirement("a", True, "unused"),
            deps.requirement("b", False, "apt install b"),
        ])
        self.assertNotIn("unused", text)
        self.assertIn("b", text)
        self.assertIn("apt install b", text)

    def test_lists_every_missing_requirement(self):
        text = deps.explain_missing([
            deps.requirement("a", False, "fix a"),
            deps.requirement("b", False, "fix b"),
        ])
        self.assertIn("fix a", text)
        self.assertIn("fix b", text)


if __name__ == "__main__":
    unittest.main()

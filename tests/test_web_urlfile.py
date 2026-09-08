"""catchfree/web/urlfile.py: where `catchfree web --daemon` publishes itself.

Every test here points XDG_RUNTIME_DIR at a throwaway tempdir first -- never
at the real one, and never at the user's actual runtime directory -- so
nothing here can collide with (or delete) a GUI a person actually has
running on the machine that runs this suite.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from catchfree.web import urlfile


class UrlfileTestCase(unittest.TestCase):
    """A fresh, isolated XDG_RUNTIME_DIR per test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self._tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)


class RuntimeDirTests(UrlfileTestCase):
    def test_lives_under_xdg_runtime_dir(self):
        self.assertEqual(urlfile.runtime_dir(), os.path.join(self._tmp.name, "catchfree"))

    def test_path_is_web_json_inside_it(self):
        self.assertEqual(urlfile.path(),
                         os.path.join(self._tmp.name, "catchfree", "web.json"))

    def test_falls_back_to_a_uid_scoped_dir_when_unset(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            del os.environ["XDG_RUNTIME_DIR"]
            fallback = urlfile.runtime_dir()
        self.assertIn(tempfile.gettempdir(), fallback)
        self.assertIn("catchfree-%d" % os.getuid(), fallback)
        self.assertTrue(fallback.endswith(os.sep + "catchfree"))


class WriteTests(UrlfileTestCase):
    def test_creates_the_directory_0700(self):
        urlfile.write("http://127.0.0.1:1", "tok", 4242)
        mode = os.stat(urlfile.runtime_dir()).st_mode & 0o777
        self.assertEqual(mode, 0o700)

    def test_writes_the_file_0600(self):
        urlfile.write("http://127.0.0.1:1", "tok", 4242)
        mode = os.stat(urlfile.path()).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_permissions_hold_even_under_a_permissive_umask(self):
        # The whole point of chmod'ing explicitly rather than trusting the
        # mode passed to os.open/os.makedirs: a umask of 0 must not leave
        # either one group- or world-readable.
        old = os.umask(0)
        try:
            urlfile.write("http://127.0.0.1:1", "tok", 4242)
        finally:
            os.umask(old)
        self.assertEqual(os.stat(urlfile.runtime_dir()).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(urlfile.path()).st_mode & 0o777, 0o600)

    def test_write_then_read_round_trips(self):
        urlfile.write("http://127.0.0.1:5555", "the-token", 999)
        data = urlfile.read()
        self.assertEqual(data, {"origin": "http://127.0.0.1:5555",
                                "token": "the-token", "pid": 999})

    def test_a_second_write_overwrites_the_first(self):
        urlfile.write("http://127.0.0.1:1", "first", 1)
        urlfile.write("http://127.0.0.1:2", "second", 2)
        self.assertEqual(urlfile.read()["token"], "second")

    def test_the_directory_need_not_already_exist(self):
        self.assertFalse(os.path.isdir(urlfile.runtime_dir()))
        urlfile.write("http://127.0.0.1:1", "tok", 1)
        self.assertTrue(os.path.isdir(urlfile.runtime_dir()))


class ReadTests(UrlfileTestCase):
    def test_none_when_nothing_was_written(self):
        self.assertIsNone(urlfile.read())

    def test_none_for_a_directory_that_does_not_exist_at_all(self):
        self.assertFalse(os.path.exists(urlfile.runtime_dir()))
        self.assertIsNone(urlfile.read())

    def test_none_for_unparsable_json(self):
        os.makedirs(urlfile.runtime_dir())
        with open(urlfile.path(), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertIsNone(urlfile.read())

    def test_none_for_valid_json_that_is_not_an_object(self):
        os.makedirs(urlfile.runtime_dir())
        with open(urlfile.path(), "w", encoding="utf-8") as fh:
            json.dump([1, 2, 3], fh)
        self.assertIsNone(urlfile.read())

    def test_none_when_a_required_key_is_missing(self):
        os.makedirs(urlfile.runtime_dir())
        with open(urlfile.path(), "w", encoding="utf-8") as fh:
            json.dump({"origin": "http://127.0.0.1:1", "token": "t"}, fh)  # no pid
        self.assertIsNone(urlfile.read())


class RemoveTests(UrlfileTestCase):
    def test_removes_a_written_file(self):
        urlfile.write("http://127.0.0.1:1", "tok", 1)
        urlfile.remove()
        self.assertIsNone(urlfile.read())

    def test_is_idempotent_and_never_raises(self):
        urlfile.remove()
        urlfile.remove()


class FindRunningTests(UrlfileTestCase):
    def test_none_when_nothing_was_published(self):
        self.assertIsNone(urlfile.find_running())

    def test_the_record_when_the_pid_is_this_very_process(self):
        # This test process is unimpeachably alive.
        urlfile.write("http://127.0.0.1:1", "tok", os.getpid())
        found = urlfile.find_running()
        self.assertEqual(found["pid"], os.getpid())
        # And find_running must not have treated a live pid as stale.
        self.assertIsNotNone(urlfile.read())

    def test_a_dead_pid_is_stale_and_the_file_is_cleaned_up(self):
        # A pid guaranteed to be dead and already reaped: spawn the
        # cheapest possible child, wait for it, and use the pid it just
        # vacated -- far more reliable across machines than guessing a
        # "surely unused" number.
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        dead_pid = child.pid
        urlfile.write("http://127.0.0.1:1", "tok", dead_pid)
        self.assertIsNone(urlfile.find_running())
        # The stale file must actually be gone, not just reported absent.
        self.assertIsNone(urlfile.read())

    def test_a_non_integer_pid_is_treated_as_stale(self):
        os.makedirs(urlfile.runtime_dir())
        with open(urlfile.path(), "w", encoding="utf-8") as fh:
            json.dump({"origin": "http://127.0.0.1:1", "token": "t", "pid": "not-a-pid"}, fh)
        self.assertIsNone(urlfile.find_running())


class UrlTests(unittest.TestCase):
    def test_joins_origin_and_token_the_way_the_server_does(self):
        record = {"origin": "http://127.0.0.1:4242", "token": "abc-123_XYZ"}
        self.assertEqual(urlfile.url(record), "http://127.0.0.1:4242/?t=abc-123_XYZ")

    def test_the_token_is_percent_encoded(self):
        record = {"origin": "http://127.0.0.1:1", "token": "a b/c"}
        self.assertEqual(urlfile.url(record), "http://127.0.0.1:1/?t=a%20b%2Fc")


if __name__ == "__main__":
    unittest.main()

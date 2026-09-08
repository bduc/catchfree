"""catchfree/web/urlfile.py: where a backgrounded (or --foreground,
self-registered) `catchfree web`/`catchfree gui` publishes itself.

Every test here points XDG_RUNTIME_DIR at a throwaway tempdir first -- never
at the real one, and never at the user's actual runtime directory -- so
nothing here can collide with (or delete) a web server or a gui a person
actually has running on the machine that runs this suite.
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

    def test_path_is_web_json_inside_it_by_default(self):
        self.assertEqual(urlfile.path(),
                         os.path.join(self._tmp.name, "catchfree", "web.json"))

    def test_path_takes_a_filename(self):
        self.assertEqual(urlfile.path(urlfile.GUI_FILENAME),
                         os.path.join(self._tmp.name, "catchfree", "gui.json"))

    def test_falls_back_to_a_uid_scoped_dir_when_unset(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            del os.environ["XDG_RUNTIME_DIR"]
            fallback = urlfile.runtime_dir()
        self.assertIn(tempfile.gettempdir(), fallback)
        self.assertIn("catchfree-%d" % os.getuid(), fallback)
        self.assertTrue(fallback.endswith(os.sep + "catchfree"))


class WriteTests(UrlfileTestCase):
    """The generic `write(fields, filename)` primitive -- web.json's own shape
    by default, so every existing web call site only had to change from three
    positional arguments to one dict.
    """

    def _fields(self):
        return {"origin": "http://127.0.0.1:1", "token": "tok", "pid": 4242}

    def test_creates_the_directory_0700(self):
        urlfile.write(self._fields())
        mode = os.stat(urlfile.runtime_dir()).st_mode & 0o777
        self.assertEqual(mode, 0o700)

    def test_writes_the_file_0600(self):
        urlfile.write(self._fields())
        mode = os.stat(urlfile.path()).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_permissions_hold_even_under_a_permissive_umask(self):
        # The whole point of chmod'ing explicitly rather than trusting the
        # mode passed to os.open/os.makedirs: a umask of 0 must not leave
        # either one group- or world-readable.
        old = os.umask(0)
        try:
            urlfile.write(self._fields())
        finally:
            os.umask(old)
        self.assertEqual(os.stat(urlfile.runtime_dir()).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(urlfile.path()).st_mode & 0o777, 0o600)

    def test_write_then_read_round_trips(self):
        urlfile.write({"origin": "http://127.0.0.1:5555", "token": "the-token", "pid": 999})
        data = urlfile.read()
        self.assertEqual(data, {"origin": "http://127.0.0.1:5555",
                                "token": "the-token", "pid": 999})

    def test_a_second_write_overwrites_the_first(self):
        urlfile.write({"origin": "http://127.0.0.1:1", "token": "first", "pid": 1})
        urlfile.write({"origin": "http://127.0.0.1:2", "token": "second", "pid": 2})
        self.assertEqual(urlfile.read()["token"], "second")

    def test_the_directory_need_not_already_exist(self):
        self.assertFalse(os.path.isdir(urlfile.runtime_dir()))
        urlfile.write(self._fields())
        self.assertTrue(os.path.isdir(urlfile.runtime_dir()))

    def test_a_filename_argument_writes_a_different_file(self):
        urlfile.write(self._fields(), urlfile.WEB_FILENAME)
        urlfile.write({"pid": 777}, urlfile.GUI_FILENAME)
        self.assertEqual(urlfile.read()["pid"], 4242)                    # web.json, the default
        self.assertEqual(urlfile.read(urlfile.GUI_FILENAME, required=("pid",))["pid"], 777)
        # Two files, genuinely independent -- writing one must not touch the
        # other's contents or its permissions.
        self.assertEqual(os.stat(urlfile.path(urlfile.GUI_FILENAME)).st_mode & 0o777, 0o600)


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

    def test_a_custom_required_set_is_honoured(self):
        os.makedirs(urlfile.runtime_dir())
        with open(urlfile.path(), "w", encoding="utf-8") as fh:
            json.dump({"pid": 4242}, fh)   # not a valid web.json (no origin/token)...
        self.assertIsNone(urlfile.read())                       # ...by the default requirement
        self.assertIsNotNone(urlfile.read(required=("pid",)))   # ...but is by a looser one


class RemoveTests(UrlfileTestCase):
    def test_removes_a_written_file(self):
        urlfile.write({"origin": "http://127.0.0.1:1", "token": "tok", "pid": 1})
        urlfile.remove()
        self.assertIsNone(urlfile.read())

    def test_is_idempotent_and_never_raises(self):
        urlfile.remove()
        urlfile.remove()

    def test_removing_one_filename_leaves_the_other_alone(self):
        urlfile.write({"origin": "http://127.0.0.1:1", "token": "tok", "pid": 1})
        urlfile.write_gui(2)
        urlfile.remove()                     # web.json, the default
        self.assertIsNone(urlfile.read())
        self.assertIsNotNone(urlfile.find_running_gui())


class FindRunningTests(UrlfileTestCase):
    def test_none_when_nothing_was_published(self):
        self.assertIsNone(urlfile.find_running())

    def test_the_record_when_the_pid_is_this_very_process(self):
        # This test process is unimpeachably alive.
        urlfile.write({"origin": "http://127.0.0.1:1", "token": "tok", "pid": os.getpid()})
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
        urlfile.write({"origin": "http://127.0.0.1:1", "token": "tok", "pid": dead_pid})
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


class GuiWrappersTests(UrlfileTestCase):
    """write_gui/find_running_gui/remove_gui: the thin, correctly-defaulted
    wrappers `catchfree gui` actually calls -- gui.json carries only a pid
    (see urlfile.py's own docstring, "Two front ends, one mechanism", for why
    that is enough and web.json's token is not needed here).
    """

    def test_write_gui_publishes_only_a_pid(self):
        urlfile.write_gui(4242)
        self.assertEqual(urlfile.read(urlfile.GUI_FILENAME, required=("pid",)),
                         {"pid": 4242})

    def test_write_gui_uses_its_own_filename_not_webs(self):
        urlfile.write_gui(4242)
        self.assertFalse(os.path.exists(urlfile.path(urlfile.WEB_FILENAME)))
        self.assertTrue(os.path.exists(urlfile.path(urlfile.GUI_FILENAME)))

    def test_find_running_gui_sees_a_live_pid(self):
        urlfile.write_gui(os.getpid())
        found = urlfile.find_running_gui()
        self.assertEqual(found, {"pid": os.getpid()})

    def test_find_running_gui_cleans_up_a_dead_pid(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        urlfile.write_gui(child.pid)
        self.assertIsNone(urlfile.find_running_gui())
        self.assertIsNone(urlfile.read(urlfile.GUI_FILENAME, required=("pid",)))

    def test_a_web_record_never_satisfies_find_running_gui(self):
        # gui.json and web.json are different files; a web.json alone must
        # never be mistaken for a running gui, or the reverse.
        urlfile.write({"origin": "http://127.0.0.1:1", "token": "t", "pid": os.getpid()})
        self.assertIsNone(urlfile.find_running_gui())

    def test_remove_gui_is_idempotent_and_leaves_web_json_alone(self):
        urlfile.write({"origin": "http://127.0.0.1:1", "token": "t", "pid": 1})
        urlfile.write_gui(os.getpid())
        urlfile.remove_gui()
        self.assertIsNone(urlfile.find_running_gui())
        self.assertIsNotNone(urlfile.read())          # web.json untouched
        urlfile.remove_gui()                          # idempotent


if __name__ == "__main__":
    unittest.main()

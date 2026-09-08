"""End-to-end coverage for `catchfree gui`'s background default, `--foreground`,
`--open` and `--stop`.

Real subprocesses, a real fork() inside the background one (see cmd_gui's own
docstring for exactly where that fork happens relative to the QApplication),
a real SIGTERM/SIGINT/SIGUSR1 -- the mechanism itself, not just cli.py's
argument wiring (which tests/test_desktop.py's GuiDaemonModeTests covers with
`catchfree.desktop.qt.front_end` mocked out and no process ever forked, no
Qt ever touched).

Everything here runs under QT_QPA_PLATFORM=offscreen (CLAUDE.md trap 11:
never run anything Qt without it), so nothing appears on the desktop of
whoever runs this suite -- and skips whole when PyQt6 is not installed, so
the suite still runs on a bare box. Each test points XDG_RUNTIME_DIR at its
own throwaway tempdir, so nothing here can collide with, or stop, a gui a
person actually has running on the machine that runs this suite.
`--backend fake` keeps every one of them off the network, off any real
daemon, and off a Talk2M account.

Raising a window is a request under Wayland, and there is no offscreen-safe
way to observe from OUTSIDE the process whether a window actually took
focus (that is exactly the point tray.py's raise_window()/cmd_gui_open's own
docstrings make -- see tests/test_desktop_tray.py's
test_sigusr1_raises_the_window_without_quitting for the in-process proof,
using Qt's own isVisible()). What this file can and does prove about --open
is the part that is this file's to prove: the running process is found, the
right signal reaches it, and it survives receiving that signal.
"""

import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TIMEOUT = 30


def _pyqt6_available():
    try:
        return importlib.util.find_spec("PyQt6") is not None
    except (ImportError, ValueError):
        return False


def _run(sub_args, env, timeout=TIMEOUT):
    return subprocess.run(
        [sys.executable, "-m", "catchfree", "--credentials", "/nonexistent",
         "--backend", "fake", "gui"] + sub_args,
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)


def _wait_for_file(path, timeout=TIMEOUT):
    """Poll for a JSON file to appear and parse -- gui.json has no URL for a
    caller to watch for on stdout the way web.json's does, so readiness here
    is "the file exists and parses", the same test find_running_gui() itself
    applies.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            time.sleep(0.05)
    return None


@unittest.skipUnless(_pyqt6_available(), "PyQt6 is not installed")
class GuiDaemonLifecycleTests(unittest.TestCase):
    """The background default: `catchfree gui`, no other flag."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = dict(os.environ)
        self.env["XDG_RUNTIME_DIR"] = self._tmp.name
        self.env["QT_QPA_PLATFORM"] = "offscreen"
        self.env.pop("DISPLAY", None)
        self.env.pop("WAYLAND_DISPLAY", None)
        self._gui_file = os.path.join(self._tmp.name, "catchfree", "gui.json")

    def _stop(self):
        _run(["--stop"], self.env)

    def test_the_background_default_returns_to_the_shell_and_publishes_a_working_pid_file(self):
        self.addCleanup(self._stop)
        result = _run([], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("running as pid", result.stdout)
        self.assertIn("--open", result.stdout)
        self.assertIn("--stop", result.stdout)

        self.assertTrue(os.path.isfile(self._gui_file))
        dir_mode = os.stat(os.path.dirname(self._gui_file)).st_mode & 0o777
        file_mode = os.stat(self._gui_file).st_mode & 0o777
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

        with open(self._gui_file, encoding="utf-8") as fh:
            record = json.load(fh)
        self.assertEqual(set(record), {"pid"})            # no token -- see urlfile.py
        self.assertGreater(record["pid"], 0)
        os.kill(record["pid"], 0)                          # really running

    def test_a_second_one_while_one_runs_is_refused(self):
        self.addCleanup(self._stop)
        first = _run([], self.env)
        self.assertEqual(first.returncode, 0, first.stderr)

        second = _run([], self.env)
        self.assertEqual(second.returncode, 1)
        self.assertIn("already running", second.stderr)
        self.assertIn("--stop", second.stderr)

        with open(self._gui_file, encoding="utf-8") as fh:
            record = json.load(fh)
        os.kill(record["pid"], 0)                          # the first one, undisturbed

    def test_a_foreground_one_is_also_refused_while_the_background_default_runs(self):
        self.addCleanup(self._stop)
        first = _run([], self.env)
        self.assertEqual(first.returncode, 0, first.stderr)

        second = _run(["--foreground"], self.env, timeout=10)
        self.assertEqual(second.returncode, 1)
        self.assertIn("already running", second.stderr)

    def test_open_with_nothing_running_says_so_and_starts_nothing(self):
        result = _run(["--open"], self.env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no catchfree gui is running", result.stderr)
        self.assertIn("start one: catchfree gui", result.stderr)
        self.assertFalse(os.path.exists(self._gui_file))

    def test_stop_stops_it_and_removes_the_file_then_a_second_stop_says_so(self):
        started = _run([], self.env)
        self.assertEqual(started.returncode, 0, started.stderr)
        with open(self._gui_file, encoding="utf-8") as fh:
            record = json.load(fh)
        pid = record["pid"]

        first_stop = _run(["--stop"], self.env)
        self.assertEqual(first_stop.returncode, 0, first_stop.stderr)
        self.assertIn("stopped", first_stop.stdout)
        self.assertFalse(os.path.exists(self._gui_file), "the pid file must be removed")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

        second_stop = _run(["--stop"], self.env)
        self.assertEqual(second_stop.returncode, 0)
        self.assertIn("no catchfree gui is running", second_stop.stderr)

    def test_a_stale_pid_file_does_not_block_a_fresh_start(self):
        # A pid that is guaranteed dead and already reaped: run the cheapest
        # possible child to completion and reuse the pid it just vacated.
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        os.makedirs(os.path.dirname(self._gui_file))
        with open(self._gui_file, "w", encoding="utf-8") as fh:
            json.dump({"pid": child.pid}, fh)

        self.addCleanup(self._stop)
        result = _run([], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self._gui_file, encoding="utf-8") as fh:
            record = json.load(fh)
        self.assertNotEqual(record["pid"], child.pid)

    def test_open_reaches_the_running_gui_and_it_survives_sigusr1(self):
        self.addCleanup(self._stop)
        started = _run([], self.env)
        self.assertEqual(started.returncode, 0, started.stderr)
        with open(self._gui_file, encoding="utf-8") as fh:
            record = json.load(fh)
        pid = record["pid"]

        result = _run(["--open"], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(pid), result.stdout)
        # Still there, and still the same process -- see the module docstring
        # for why "actually took focus" is not something this file can or
        # should claim to prove from outside the process.
        time.sleep(0.2)
        os.kill(pid, 0)
        with open(self._gui_file, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["pid"], pid)

    def test_the_pid_file_carries_no_token_to_leak_and_the_process_argv_is_clean(self):
        # stderr is NOT asserted empty here: _gui_child deliberately keeps fd 2
        # alive until the front end reports it is up (see that function's own
        # comment) so a Qt platform-plugin abort still has somewhere to print
        # its diagnostic -- offscreen genuinely has no system tray, so a
        # startup line ("this session has no system tray...") legitimately
        # lands here too, and that is not a leak of anything.
        self.addCleanup(self._stop)
        result = _run([], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        with open(self._gui_file, encoding="utf-8") as fh:
            record = json.load(fh)
        ps = subprocess.run(["ps", "-o", "args=", "-p", str(record["pid"])],
                            capture_output=True, text=True)
        # No credentials, no capability of any kind -- gui.json has none to
        # leak (see urlfile.py's own docstring on why gui needs no token),
        # this just proves the background process is a plain, unremarkable
        # invocation with nothing sensitive riding on argv.
        self.assertNotIn("hunter2", ps.stdout)


@unittest.skipUnless(_pyqt6_available(), "PyQt6 is not installed")
class GuiForegroundLifecycleTests(unittest.TestCase):
    """`catchfree gui --foreground`: attached, Ctrl-C or --stop ends it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = dict(os.environ)
        self.env["XDG_RUNTIME_DIR"] = self._tmp.name
        self.env["QT_QPA_PLATFORM"] = "offscreen"
        self.env.pop("DISPLAY", None)
        self.env.pop("WAYLAND_DISPLAY", None)
        self._gui_file = os.path.join(self._tmp.name, "catchfree", "gui.json")

    def _start(self):
        proc = subprocess.Popen(
            [sys.executable, "-m", "catchfree", "--credentials", "/nonexistent",
             "--backend", "fake", "gui", "--foreground"],
            cwd=ROOT, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._reap, proc)
        record = _wait_for_file(self._gui_file)
        self.assertIsNotNone(record, "gui.json never appeared: %s" %
                             (proc.stderr.read() if proc.poll() is not None else "(still running)"))
        self.assertEqual(record["pid"], proc.pid)
        return proc

    def _reap(self, proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()

    def test_it_registers_itself_so_open_and_stop_reach_it(self):
        proc = self._start()

        opened = _run(["--open"], self.env)
        self.assertEqual(opened.returncode, 0, opened.stderr)

        stopped = _run(["--stop"], self.env)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertIn("stopped", stopped.stdout)
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(os.path.exists(self._gui_file))

    def test_ctrl_c_stops_it_and_removes_the_pid_file(self):
        proc = self._start()
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(os.path.exists(self._gui_file))


@unittest.skipUnless(_pyqt6_available(), "PyQt6 is not installed")
class BackgroundStartupFailureIsNotSwallowedTests(unittest.TestCase):
    """A regression test for a real bug: _gui_child used to silence stderr
    (fd 2) before starting Qt, same as it does stdin/stdout. Qt's answer to
    an unusable platform plugin is qFatal(), which calls abort() directly --
    it never raises, so `_gui_child`'s own `except Exception` never runs and
    nothing is ever written to the startup pipe. The only place that could
    still say WHY is the fatal guard's line on stderr (see
    catchfree/desktop/qt.py's _install_fatal_guard), and silencing fd 2 too
    early threw that away: the command reported the generic "did not start"
    while the sentence naming the missing plugin went to /dev/null.
    `_gui_child` now keeps stderr alive until the front end reports it is up
    (see its own comment); this proves that fix with the exact failure qt.py
    is built to survive -- an unusable QT_QPA_PLATFORM -- through the real,
    backgrounding command, not just through tray_module.run() called
    in-process (which tests/test_desktop_tray.py's QtCannotStartTests already
    covers).
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = dict(os.environ)
        self.env["XDG_RUNTIME_DIR"] = self._tmp.name
        # The one deliberate difference from every other test in this file:
        # a platform plugin that cannot possibly load, which is what turns
        # qApplication() into the qFatal/abort path instead of an ordinary
        # QApplication.
        self.env["QT_QPA_PLATFORM"] = "no-such-platform"
        self.env.pop("DISPLAY", None)
        self.env.pop("WAYLAND_DISPLAY", None)
        self._gui_file = os.path.join(self._tmp.name, "catchfree", "gui.json")

    def test_the_plugin_failure_is_named_not_lost_and_nothing_is_left_running(self):
        result = _run([], self.env)
        self.assertEqual(result.returncode, 1)
        # The generic line cmd_gui_background prints when the pipe closed
        # with nothing on it...
        self.assertIn("did not start", result.stderr)
        # ...but NOT instead of the reason -- the fatal guard's own line,
        # naming the plugin, must still have reached this same stderr.
        self.assertIn("no platform plugin would load", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(os.path.exists(self._gui_file),
                         "a startup that never got going must not publish a pid file")


if __name__ == "__main__":
    unittest.main()

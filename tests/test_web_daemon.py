"""End-to-end coverage for `catchfree web --daemon`/`--open`/`--stop`.

Real subprocesses, a real fork() inside them, a real SIGTERM -- the
mechanism itself, not just cli.py's argument wiring (which test_cli.py
covers with web_server.run() mocked out and no process ever forked).

Each test points XDG_RUNTIME_DIR at its own throwaway tempdir, so nothing
here can collide with, or stop, a GUI a person actually has running on the
machine that runs this suite. `--backend fake` keeps every one of them off
the network, off any real daemon, and off a Talk2M account. `--no-browser`
is passed on every single invocation, including --open and --stop (where it
is a no-op for --stop and skips the browser for --open) -- nothing here may
ever call webbrowser.open for real, since DISPLAY/WAYLAND_DISPLAY are
stripped but not guaranteed absent from every environment this might run in.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TIMEOUT = 20


def _run(sub_args, env):
    return subprocess.run(
        [sys.executable, "-m", "catchfree", "--credentials", "/nonexistent",
         "--backend", "fake", "web"] + sub_args,
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=TIMEOUT)


class DaemonLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = dict(os.environ)
        self.env["XDG_RUNTIME_DIR"] = self._tmp.name
        # Belt and suspenders on top of --no-browser: a stray webbrowser.open
        # would still find no display to open on.
        self.env.pop("DISPLAY", None)
        self.env.pop("WAYLAND_DISPLAY", None)
        self._url_file = os.path.join(self._tmp.name, "catchfree", "web.json")

    def _stop(self):
        # Best-effort cleanup for a test that starts a daemon and then fails
        # before its own --stop: must never leave a server running past this
        # suite.
        _run(["--stop", "--no-browser"], self.env)

    def test_daemon_returns_to_the_shell_and_publishes_a_working_url_file(self):
        self.addCleanup(self._stop)
        result = _run(["--daemon", "--no-browser"], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("http://127.0.0.1:", result.stdout)
        self.assertIn("--stop", result.stdout)

        self.assertTrue(os.path.isfile(self._url_file))
        dir_mode = os.stat(os.path.dirname(self._url_file)).st_mode & 0o777
        file_mode = os.stat(self._url_file).st_mode & 0o777
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

        with open(self._url_file, encoding="utf-8") as fh:
            record = json.load(fh)
        self.assertTrue(record["origin"].startswith("http://127.0.0.1:"))
        self.assertTrue(record["token"])
        self.assertGreater(record["pid"], 0)

        # The published server really answers -- proves --daemon did not
        # just print a URL and quit.
        with urllib.request.urlopen(record["origin"] + "/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)

    def test_a_second_daemon_while_one_runs_is_refused(self):
        self.addCleanup(self._stop)
        first = _run(["--daemon", "--no-browser"], self.env)
        self.assertEqual(first.returncode, 0, first.stderr)

        second = _run(["--daemon", "--no-browser"], self.env)
        self.assertEqual(second.returncode, 1)
        self.assertIn("already running", second.stderr)
        self.assertIn("--stop", second.stderr)

        # And the first one is still the one running -- refused, not replaced.
        with open(self._url_file, encoding="utf-8") as fh:
            record = json.load(fh)
        with urllib.request.urlopen(record["origin"] + "/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)

    def test_open_with_nothing_running_says_so_and_starts_nothing(self):
        result = _run(["--open", "--no-browser"], self.env)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no catchfree web is running", result.stderr)
        self.assertIn("--daemon", result.stderr)
        self.assertFalse(os.path.exists(self._url_file))

    def test_stop_stops_it_and_removes_the_file_then_a_second_stop_says_so(self):
        started = _run(["--daemon", "--no-browser"], self.env)
        self.assertEqual(started.returncode, 0, started.stderr)
        with open(self._url_file, encoding="utf-8") as fh:
            record = json.load(fh)
        pid = record["pid"]

        first_stop = _run(["--stop", "--no-browser"], self.env)
        self.assertEqual(first_stop.returncode, 0, first_stop.stderr)
        self.assertIn("stopped", first_stop.stdout)
        self.assertFalse(os.path.exists(self._url_file), "the URL file must be removed")
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

        second_stop = _run(["--stop", "--no-browser"], self.env)
        self.assertEqual(second_stop.returncode, 0)
        self.assertIn("no catchfree web is running", second_stop.stderr)

    def test_a_stale_url_file_does_not_block_a_fresh_daemon(self):
        # A pid that is guaranteed dead and already reaped: run the cheapest
        # possible child to completion and reuse the pid it just vacated.
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        os.makedirs(os.path.dirname(self._url_file))
        with open(self._url_file, "w", encoding="utf-8") as fh:
            json.dump({"origin": "http://127.0.0.1:1", "token": "stale", "pid": child.pid}, fh)

        self.addCleanup(self._stop)
        result = _run(["--daemon", "--no-browser"], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self._url_file, encoding="utf-8") as fh:
            record = json.load(fh)
        self.assertNotEqual(record["pid"], child.pid)
        self.assertNotEqual(record["token"], "stale")

    def test_open_reaches_the_already_running_server_without_a_fresh_login(self):
        self.addCleanup(self._stop)
        started = _run(["--daemon", "--no-browser"], self.env)
        self.assertEqual(started.returncode, 0, started.stderr)

        result = _run(["--open", "--no-browser"], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("http://127.0.0.1:", result.stdout)

    def test_the_token_is_in_neither_the_daemon_process_argv_nor_stderr(self):
        # The daemon process's own command line never carries the token (it
        # is generated inside the process, from secrets.token_urlsafe) -- and
        # nothing it does prints it either, since stdout/stderr are
        # redirected to /dev/null immediately after the fork.
        self.addCleanup(self._stop)
        result = _run(["--daemon", "--no-browser"], self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(self._url_file, encoding="utf-8") as fh:
            record = json.load(fh)
        ps = subprocess.run(["ps", "-o", "args=", "-p", str(record["pid"])],
                            capture_output=True, text=True)
        self.assertNotIn(record["token"], ps.stdout)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()

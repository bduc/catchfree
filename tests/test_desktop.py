"""The desktop front end's decisions, tested without Qt.

Everything in here runs on a machine with no PyQt6 at all, which is the point:
`catchfree.desktop.menu` and `catchfree.desktop.qt` are standard-library only,
and the three soft-failure paths have to be provable without uninstalling
anything. The half that genuinely needs a QApplication lives in
tests/test_desktop_tray.py.
"""

import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from catchfree import cli
from catchfree.desktop import menu, qt
from catchfree.session import State

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_RUNTIME_DIR = None
_PREVIOUS_XDG_RUNTIME_DIR = None


def setUpModule():
    """Point XDG_RUNTIME_DIR at a throwaway tempdir for the whole file.

    Several tests below call cli.main([..., "gui"]) for real, past the point
    where cmd_gui asks catchfree.web.urlfile.find_running_gui() whether a gui
    is already running -- that call is genuinely unmocked in most of them,
    the same way test_cli.py's WebSubcommandTests needs an isolated
    XDG_RUNTIME_DIR for the equivalent web check (see that file's own
    setUp). Without this, these tests would read -- and race -- whatever
    real `catchfree gui` a person running this suite happens to have up.
    """
    global _RUNTIME_DIR, _PREVIOUS_XDG_RUNTIME_DIR
    _RUNTIME_DIR = tempfile.mkdtemp(prefix="catchfree-desktop-cli-tests-")
    _PREVIOUS_XDG_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR")
    os.environ["XDG_RUNTIME_DIR"] = _RUNTIME_DIR


def tearDownModule():
    if _PREVIOUS_XDG_RUNTIME_DIR is None:
        os.environ.pop("XDG_RUNTIME_DIR", None)
    else:
        os.environ["XDG_RUNTIME_DIR"] = _PREVIOUS_XDG_RUNTIME_DIR
    if _RUNTIME_DIR:
        shutil.rmtree(_RUNTIME_DIR, ignore_errors=True)


def snapshot(state=State.IDLE, status=None, stats=None, fleet=()):
    """A Bridge.snapshot()-shaped dict with only the keys the tray reads."""
    return {"state": state, "status": status, "stats": stats, "fleet": list(fleet)}


class TrayStateTests(unittest.TestCase):
    def test_the_five_states_and_nothing_else(self):
        self.assertEqual(menu.TRAY_STATES,
                         ("connected", "connecting", "degraded", "idle", "failed"))

    def test_idle_with_nothing_behind_it_is_idle(self):
        self.assertEqual(menu.tray_state(None), menu.IDLE)
        self.assertEqual(menu.tray_state(snapshot()), menu.IDLE)

    def test_a_live_tunnel_is_connected(self):
        self.assertEqual(menu.tray_state(snapshot(State.CONNECTED)), menu.CONNECTED)

    def test_a_route_conflict_is_degraded_not_connected(self):
        # A live tunnel with one subnet on host routes instead. Amber, not
        # green: reporting it as plain "connected" is a claim that everything
        # routed as asked, and the one person who needs to know otherwise is
        # exactly the one staring at the panel wondering why only one address
        # answers. The web UI has drawn this amber since it was written.
        state = snapshot(State.CONNECTED, status={"device": {"name": "DRYER-2"},
                                                  "conflict": "192.168.1.0/24"})
        self.assertEqual(menu.tray_state(state), menu.DEGRADED)
        self.assertIn(menu.DEGRADED, menu.LIVE_STATES)
        self.assertIn(menu.CONNECTED, menu.LIVE_STATES)

    def test_disconnecting_a_conflicted_tunnel_is_still_just_connecting(self):
        # The conflict belongs to a LIVE tunnel. Once it is coming down, where
        # the state machine is is the truer description.
        state = snapshot(State.DISCONNECTING, status={"conflict": "192.168.1.0/24"})
        self.assertEqual(menu.tray_state(state), menu.CONNECTING)

    def test_disconnecting_looks_like_connecting_not_like_a_fifth_state(self):
        self.assertEqual(menu.tray_state(snapshot(State.DISCONNECTING)), menu.CONNECTING)

    def test_a_submitted_connect_shows_before_the_daemon_has_answered(self):
        # The snapshot still says idle -- the daemon has not been asked yet --
        # and this is the one second someone is actually watching the icon.
        self.assertEqual(menu.tray_state(snapshot(), pending="LINE-3"), menu.CONNECTING)

    def test_a_failure_only_counts_once_the_session_is_back_in_idle(self):
        fail = {"step": "tunnel", "status": "fail", "message": "no route"}
        self.assertEqual(menu.tray_state(snapshot(), fail), menu.FAILED)
        # Still unwinding: the state machine's own word is the truer one.
        self.assertEqual(menu.tray_state(snapshot(State.DISCONNECTING), fail),
                         menu.CONNECTING)


class HeadlineTests(unittest.TestCase):
    def test_idle_says_so_and_offers_no_second_line(self):
        title, detail = menu.headline(snapshot(), menu.IDLE)
        self.assertEqual(title, "Not connected")
        self.assertEqual(detail, "")

    def test_connected_names_the_device_and_shows_uptime_and_throughput(self):
        state = snapshot(State.CONNECTED,
                         status={"device": {"id": 3, "name": "LINE-3"},
                                 "since": 1000.0, "conflict": None},
                         stats={"rxRate": 2560, "txRate": 700})
        title, detail = menu.headline(state, menu.CONNECTED, now=1000.0 + 3725)
        self.assertEqual(title, "LINE-3")
        self.assertIn("up 1:02:05", detail)
        self.assertIn("in 2.5 KiB/s", detail)
        self.assertIn("out 700 B/s", detail)

    def test_a_route_conflict_is_named_but_stays_a_connection(self):
        state = snapshot(State.CONNECTED,
                         status={"device": {"name": "DRYER-2"}, "since": 1000.0,
                                 "conflict": "192.168.1.0/24"},
                         stats={})
        # DEGRADED, which is what tray_state answers for this snapshot: the
        # headline still reads as a connection, and the icon beside it is amber.
        title, detail = menu.headline(state, menu.DEGRADED, now=1000.0)
        self.assertEqual(title, "DRYER-2")
        self.assertIn("192.168.1.0/24 routed by host", detail)
        self.assertIn("up ", detail)

    def test_connecting_names_the_device_the_click_asked_for(self):
        title, _detail = menu.headline(snapshot(), menu.CONNECTING,
                                       pending_name="OVEN-12")
        self.assertEqual(title, "Connecting to OVEN-12")

    def test_a_connected_status_with_no_device_never_borrows_the_pending_name(self):
        state = snapshot(State.CONNECTED, status={"device": None, "since": None})
        title, _detail = menu.headline(state, menu.CONNECTED, pending_name="OVEN-12")
        self.assertEqual(title, "Connected")

    def test_disconnecting_says_disconnecting(self):
        state = snapshot(State.DISCONNECTING, status={"device": {"name": "PUMP-7"}})
        title, _detail = menu.headline(state, menu.CONNECTING)
        self.assertEqual(title, "Disconnecting PUMP-7")

    def test_a_failure_shows_the_event_that_explains_it(self):
        fail = {"step": "device", "status": "fail", "message": "the Ewon is offline"}
        title, detail = menu.headline(snapshot(), menu.FAILED, fail)
        self.assertEqual(title, "Connection failed")
        self.assertEqual(detail, "the Ewon is offline")


class UptimeTests(unittest.TestCase):
    def test_under_an_hour_drops_the_hours(self):
        self.assertEqual(menu.uptime_text(1000.0, now=1000.0 + 125), "2:05")

    def test_over_an_hour_keeps_them(self):
        self.assertEqual(menu.uptime_text(1000.0, now=1000.0 + 3725), "1:02:05")

    def test_an_unknown_since_is_a_dash_never_a_zero(self):
        self.assertEqual(menu.uptime_text(None), menu.DASH)
        self.assertEqual(menu.uptime_text(""), menu.DASH)
        self.assertEqual(menu.uptime_text("not a time"), menu.DASH)

    def test_a_clock_that_stepped_backwards_reads_zero_not_a_negative(self):
        self.assertEqual(menu.uptime_text(2000.0, now=1000.0), "0:00")


class ThroughputTests(unittest.TestCase):
    def test_a_first_sample_with_no_rate_yet_is_a_dash(self):
        self.assertEqual(menu.throughput_text({"rxRate": None, "txRate": None}),
                         "in -  out -")

    def test_totals_render_through_the_cli_formatter(self):
        self.assertEqual(menu.traffic_text({"rxBytes": 1536, "txBytes": None}),
                         "1.5 KiB in / - out")


class CanDisconnectTests(unittest.TestCase):
    def test_idle_offers_nothing_to_disconnect(self):
        self.assertFalse(menu.can_disconnect(snapshot()))
        self.assertFalse(menu.can_disconnect(None))

    def test_every_other_state_does(self):
        for state in (State.CONNECTING, State.CONNECTED, State.DISCONNECTING):
            self.assertTrue(menu.can_disconnect(snapshot(state)), state)


class RecentDevicesTests(unittest.TestCase):
    FLEET = [
        {"id": 1, "name": "MACHINE-042", "status": "online",
         "lastSeen": "2026-09-07T10:00:00"},
        {"id": 2, "name": "PUMP-7", "status": "offline", "lastSeen": None},
        {"id": 3, "name": "LINE-3", "status": "online",
         "lastSeen": "2026-09-07T12:00:00"},
        {"id": 4, "name": "OVEN-12", "status": "online", "lastSeen": None},
    ]

    def test_what_this_tray_connected_to_comes_first_in_that_order(self):
        rows = menu.recent_devices(self.FLEET, recent_ids=["4", "1"])
        self.assertEqual([r["name"] for r in rows][:2], ["OVEN-12", "MACHINE-042"])

    def test_the_rest_is_filled_with_online_devices_most_recently_seen_first(self):
        rows = menu.recent_devices(self.FLEET, recent_ids=[])
        self.assertEqual([r["name"] for r in rows],
                         ["LINE-3", "MACHINE-042", "OVEN-12"])

    def test_an_offline_device_is_never_offered(self):
        rows = menu.recent_devices(self.FLEET, recent_ids=[])
        self.assertNotIn("PUMP-7", [r["name"] for r in rows])

    def test_a_remembered_device_is_offered_even_when_it_is_offline_now(self):
        # It is what someone asked for last time; whether Talk2M currently
        # calls it online is the connect attempt's business, not the menu's.
        rows = menu.recent_devices(self.FLEET, recent_ids=["2"])
        self.assertEqual(rows[0]["name"], "PUMP-7")

    def test_the_connected_device_is_not_offered_a_second_time(self):
        rows = menu.recent_devices(self.FLEET, recent_ids=["3"], exclude=3)
        self.assertNotIn("LINE-3", [r["name"] for r in rows])

    def test_nothing_is_listed_twice(self):
        rows = menu.recent_devices(self.FLEET, recent_ids=["3", "3", "1"])
        names = [r["name"] for r in rows]
        self.assertEqual(len(names), len(set(names)))

    def test_the_list_stays_short(self):
        fleet = [{"id": i, "name": "SITE-%03d" % i, "status": "online",
                  "lastSeen": "2026-09-07T10:00:00"} for i in range(50)]
        self.assertEqual(len(menu.recent_devices(fleet)), menu.RECENT_LIMIT)

    def test_a_remembered_id_no_longer_in_the_fleet_is_dropped(self):
        rows = menu.recent_devices(self.FLEET, recent_ids=["999"])
        self.assertNotIn("999", [str(r["id"]) for r in rows])

    def test_an_empty_fleet_is_an_empty_list_not_a_crash(self):
        self.assertEqual(menu.recent_devices([], recent_ids=["1"]), [])
        self.assertEqual(menu.recent_devices(None), [])


class SoftFailureMode1Tests(unittest.TestCase):
    """PyQt6 is not installed."""

    def test_load_raises_unavailable_with_the_install_command(self):
        with mock.patch.object(qt, "_import_qt",
                               side_effect=ImportError("No module named 'PyQt6'")):
            with self.assertRaises(qt.Unavailable) as caught:
                qt.load()
        self.assertEqual(caught.exception.reason, qt.REASON_BINDING)
        self.assertIn("PyQt6 is not installed", str(caught.exception))
        self.assertIn("sudo apt install python3-pyqt6", str(caught.exception))

    def test_the_import_error_is_not_chained_into_a_traceback(self):
        # `raise ... from None`: no __cause__, and the implicit context
        # suppressed, so an unhandled one would not print "During handling of
        # the above exception, another exception occurred" and two stacks.
        with mock.patch.object(qt, "_import_qt", side_effect=ImportError("boom")):
            with self.assertRaises(qt.Unavailable) as caught:
                qt.load()
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_the_command_exits_non_zero_with_one_line_and_no_traceback(self):
        with mock.patch.object(qt, "_import_qt", side_effect=ImportError("nope")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "fake", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("PyQt6 is not installed", err.getvalue())
        self.assertIn("sudo apt install python3-pyqt6", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_check_reports_it_and_exits_one(self):
        out = io.StringIO()
        with mock.patch.object(qt, "_import_qt", side_effect=ImportError("nope")):
            code = qt.check(out=out)
        self.assertEqual(code, 1)
        self.assertIn("PyQt6         not installed", out.getvalue())
        self.assertIn("sudo apt install python3-pyqt6", out.getvalue())


class SoftFailureMode2Tests(unittest.TestCase):
    """PyQt6 is installed but Qt has nothing to draw on."""

    def test_no_display_at_all_is_detected_before_qt_is_asked(self):
        with mock.patch.dict(os.environ, clear=False) as _env:
            for name in ("DISPLAY", "WAYLAND_DISPLAY", "QT_QPA_PLATFORM"):
                os.environ.pop(name, None)
            self.assertTrue(qt.display_missing())

    def test_a_display_is_enough(self):
        with mock.patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False):
            os.environ.pop("QT_QPA_PLATFORM", None)
            self.assertFalse(qt.display_missing())

    def test_an_explicit_platform_is_trusted_over_the_environment(self):
        with mock.patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen"}, clear=False):
            os.environ.pop("DISPLAY", None)
            os.environ.pop("WAYLAND_DISPLAY", None)
            self.assertFalse(qt.display_missing())

    def test_front_end_refuses_before_importing_anything_qt_shaped(self):
        with mock.patch.object(qt, "load", return_value=None), \
             mock.patch.object(qt, "display_missing", return_value=True):
            with self.assertRaises(qt.Unavailable) as caught:
                qt.front_end()
        self.assertEqual(caught.exception.reason, qt.REASON_DISPLAY)

    def test_the_advice_for_no_display_is_the_browser_ui(self):
        with mock.patch.object(qt, "display_missing", return_value=True), \
             mock.patch.object(qt, "load", return_value=None), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "fake", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("there is no display", err.getvalue())
        self.assertIn("catchfree web", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


class SoftFailureMode3Tests(unittest.TestCase):
    """Qt starts, but there is no system tray.

    NOT A FAILURE ANY MORE. It was one while the tray was the whole front end;
    the fleet window opens without an icon, so this costs the panel entry and
    nothing else. Exercised for real against the offscreen platform in
    tests/test_desktop_tray.py, which is the point of that plugin here: it
    genuinely reports no tray. This half only checks the wording and the exit
    code, which needs no Qt.
    """

    def test_the_message_names_the_missing_piece_and_the_way_out(self):
        self.assertIn("no system tray", qt.TRAY_MESSAGE)
        # The way out is the window's own Quit, not the browser: the front end
        # is running, it just has no icon.
        self.assertIn("Ctrl+Q", qt.TRAY_MESSAGE)

    def test_nothing_raises_unavailable_for_a_missing_tray_any_more(self):
        # The reason code is deliberately kept -- --check still reports the
        # condition, and a future front end that genuinely needs a tray would
        # want it back with its meaning intact -- but nothing may raise it.
        source_root = os.path.join(REPO_ROOT, "catchfree")
        offenders = []
        for root, dirs, files in os.walk(source_root):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                with open(path, "r", encoding="utf-8") as handle:
                    for number, line in enumerate(handle, 1):
                        # An actual raise statement, not prose about one --
                        # this file's own comments say REASON_TRAY is no
                        # longer raised, and a substring match would flag them.
                        if line.strip().startswith("raise") and "REASON_TRAY" in line:
                            offenders.append("%s:%d" % (path, number))
        self.assertEqual(offenders, [])

    def test_the_command_does_not_refuse_before_it_has_even_started(self):
        # cmd_gui must not turn a missing tray into an exit code of its own:
        # whatever front_end.run() returns is the answer, and mode 3 returns
        # the event loop's own 0.
        #
        # --foreground: without it, this would be the no-flags-at-all default,
        # which forks for real (see cmd_gui_background) -- fine against a real
        # Qt front end, wrong against `fake_front_end`, a Mock that never
        # invokes the `ready` callback the child relies on to report success.
        # The real fork path is exercised end to end, with a real subprocess,
        # in tests/test_gui_daemon.py; this one stays a same-process unit test
        # by taking the attached shape, exactly as WebSubcommandTests does for
        # `web` (see that class's own _argv docstring).
        fake_front_end = mock.Mock()
        fake_front_end.run.return_value = 0
        with mock.patch.object(qt, "front_end", return_value=fake_front_end), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["--credentials", "/nonexistent", "--backend", "fake",
                             "gui", "--foreground"])
        self.assertEqual(code, 0)
        self.assertTrue(fake_front_end.run.called)


class GuiDaemonModeTests(unittest.TestCase):
    """The default (backgrounded)/--foreground/--open/--stop wiring for
    `catchfree gui`, mirroring test_cli.py's WebDaemonModeTests for `web`.

    Real fork()/setsid()/SIGTERM/SIGUSR1 against a real subprocess (and a
    real, offscreen QApplication) is covered end to end in
    tests/test_gui_daemon.py; this class checks cmd_gui's own logic --
    refusals, messages, what talks to what -- without ever actually forking.
    qt.front_end is mocked to return a stand-in module wherever a test needs
    to get past the Qt-availability check (the same technique
    SoftFailureMode3Tests uses above), so every test here runs on a bare box
    with no PyQt6 at all, exactly like the rest of this file -- unlike
    test_a_desktop_app_never_runs_as_root above, which predates this task and
    happens to only need Qt to get as far as the backend refusal it is
    actually testing.
    """

    def _fake_front_end(self):
        front_end = mock.Mock()
        front_end.run.return_value = 0
        return front_end

    def test_the_three_flags_are_registered_and_default_to_false(self):
        args = cli.build_parser().parse_args(["gui"])
        self.assertFalse(args.foreground)
        self.assertFalse(args.open)
        self.assertFalse(args.stop)

    def test_foreground_open_and_stop_are_mutually_exclusive(self):
        parser = cli.build_parser()
        for combo in (["--foreground", "--open"], ["--foreground", "--stop"],
                     ["--open", "--stop"], ["--foreground", "--open", "--stop"]):
            with self.assertRaises(SystemExit):
                with redirect_stderr(io.StringIO()):
                    parser.parse_args(["gui", *combo])

    # -- --stop/--open need no Qt at all ---------------------------------

    def test_stop_and_open_never_touch_qt(self):
        with mock.patch.object(qt, "front_end",
                               side_effect=AssertionError("must not touch Qt")), \
             mock.patch("catchfree.web.urlfile.find_running_gui", return_value=None), \
             mock.patch.object(cli.os, "kill",
                               side_effect=AssertionError("nothing to signal")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            stop_code = cli.main(["--credentials", "/nonexistent", "gui", "--stop"])
            open_code = cli.main(["--credentials", "/nonexistent", "gui", "--open"])
        self.assertEqual(stop_code, 0)
        self.assertEqual(open_code, 1)

    def test_stop_says_nothing_running_when_nothing_is_published(self):
        with mock.patch("catchfree.web.urlfile.find_running_gui", return_value=None), \
             mock.patch.object(cli.os, "kill",
                               side_effect=AssertionError("nothing to signal")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "gui", "--stop"])
        self.assertEqual(code, 0)
        self.assertIn("no catchfree gui is running", err.getvalue())

    def test_stop_signals_sigterm_and_confirms_once_the_pid_is_gone(self):
        kills = []

        def fake_kill(pid, sig):
            kills.append((pid, sig))
            if sig == 0 and len(kills) > 1:
                raise ProcessLookupError()

        with mock.patch("catchfree.web.urlfile.find_running_gui",
                        return_value={"pid": 4242}), \
             mock.patch("catchfree.web.urlfile.remove_gui") as remove, \
             mock.patch.object(cli.os, "kill", side_effect=fake_kill), \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(["--credentials", "/nonexistent", "gui", "--stop"])
        self.assertEqual(code, 0)
        self.assertIn("stopped", out.getvalue())
        self.assertEqual(kills[0], (4242, signal.SIGTERM))
        remove.assert_called_once()

    def test_stop_cleans_up_a_file_whose_pid_is_already_gone(self):
        with mock.patch("catchfree.web.urlfile.find_running_gui",
                        return_value={"pid": 4242}), \
             mock.patch("catchfree.web.urlfile.remove_gui") as remove, \
             mock.patch.object(cli.os, "kill", side_effect=ProcessLookupError), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "gui", "--stop"])
        self.assertEqual(code, 0)
        self.assertIn("no catchfree gui is running", err.getvalue())
        remove.assert_called_once()

    def test_open_says_so_and_starts_nothing_when_no_gui_is_published(self):
        with mock.patch("catchfree.web.urlfile.find_running_gui", return_value=None), \
             mock.patch.object(cli.os, "kill",
                               side_effect=AssertionError("nothing to signal")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "gui", "--open"])
        self.assertEqual(code, 1)
        self.assertIn("no catchfree gui is running", err.getvalue())
        self.assertIn("start one: catchfree gui", err.getvalue())

    def test_open_sends_sigusr1_to_the_published_pid(self):
        kills = []
        with mock.patch("catchfree.web.urlfile.find_running_gui",
                        return_value={"pid": 4242}), \
             mock.patch.object(cli.os, "kill",
                               side_effect=lambda pid, sig: kills.append((pid, sig))), \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            code = cli.main(["--credentials", "/nonexistent", "gui", "--open"])
        self.assertEqual(code, 0)
        self.assertEqual(kills, [(4242, signal.SIGUSR1)])
        self.assertIn("4242", out.getvalue())

    def test_open_cleans_up_a_file_whose_pid_is_already_gone(self):
        with mock.patch("catchfree.web.urlfile.find_running_gui",
                        return_value={"pid": 4242}), \
             mock.patch("catchfree.web.urlfile.remove_gui") as remove, \
             mock.patch.object(cli.os, "kill", side_effect=ProcessLookupError), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "gui", "--open"])
        self.assertEqual(code, 1)
        self.assertIn("no catchfree gui is running", err.getvalue())
        remove.assert_called_once()

    # -- the default (no mode flag): refused before anything is forked -----

    def test_background_refuses_when_a_gui_is_already_published(self):
        with mock.patch.object(qt, "front_end", return_value=self._fake_front_end()), \
             mock.patch("catchfree.web.urlfile.find_running_gui",
                        return_value={"pid": 4242}), \
             mock.patch.object(cli.os, "fork",
                               side_effect=AssertionError("must not fork")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "fake", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("already running", err.getvalue())
        self.assertIn("--stop", err.getvalue())

    def test_background_refuses_the_same_way_the_foreground_path_does(self):
        # _resolve_web_backend's refusals (--backend direct here) are shared
        # code; this just proves the background default actually reaches it,
        # and before any fork.
        with mock.patch.object(qt, "front_end", return_value=self._fake_front_end()), \
             mock.patch("catchfree.web.urlfile.find_running_gui", return_value=None), \
             mock.patch.object(cli.os, "fork",
                               side_effect=AssertionError("must not fork")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "direct", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("gui subcommand never runs as a privileged", err.getvalue())

    def test_background_refuses_outright_with_no_fork_on_the_platform(self):
        real_hasattr = cli.hasattr if hasattr(cli, "hasattr") else hasattr

        def no_fork(obj, name):
            if obj is cli.os and name == "fork":
                return False
            return real_hasattr(obj, name)

        with mock.patch.object(qt, "front_end", return_value=self._fake_front_end()), \
             mock.patch("catchfree.web.urlfile.find_running_gui", return_value=None), \
             mock.patch.object(cli, "hasattr", no_fork, create=True), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "fake", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("fork", err.getvalue())
        self.assertIn("--foreground", err.getvalue())

    # -- --foreground -----------------------------------------------------

    def test_foreground_refuses_when_a_gui_is_already_published(self):
        front_end = self._fake_front_end()
        with mock.patch.object(qt, "front_end", return_value=front_end), \
             mock.patch("catchfree.web.urlfile.find_running_gui",
                        return_value={"pid": 4242}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "fake",
                             "gui", "--foreground"])
        self.assertEqual(code, 1)
        self.assertIn("already running", err.getvalue())
        front_end.run.assert_not_called()

    def test_foreground_registers_itself_so_open_and_stop_can_find_it(self):
        front_end = self._fake_front_end()
        with mock.patch.object(qt, "front_end", return_value=front_end), \
             mock.patch("catchfree.web.urlfile.find_running_gui", return_value=None), \
             mock.patch("catchfree.web.urlfile.remove_gui") as remove, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = cli.main(["--credentials", "/nonexistent", "--backend", "fake",
                             "gui", "--foreground"])
        self.assertEqual(code, 0)
        self.assertIs(front_end.run.call_args.kwargs["ready"], cli._register_gui_running)
        remove.assert_called_once()


class CommandWiringTests(unittest.TestCase):
    def test_help_lists_gui_alongside_web(self):
        parser = cli.build_parser()
        with io.StringIO() as buffer:
            parser.print_help(buffer)
            text = buffer.getvalue()
        self.assertIn("gui", text)
        self.assertIn("web", text)

    def test_check_is_a_flag_on_gui(self):
        args = cli.build_parser().parse_args(["gui", "--check"])
        self.assertEqual(args.cmd, "gui")
        self.assertTrue(args.check)

    def test_a_desktop_app_never_runs_as_root(self):
        # --backend direct is an in-process, privileged session. The same
        # refusal `web` gets, named for this subcommand.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "direct", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("gui subcommand never runs as a privileged", err.getvalue())

    def test_web_keeps_its_own_wording_for_the_same_refusal(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "--backend", "direct", "web"])
        self.assertEqual(code, 1)
        self.assertIn("web subcommand never runs as a privileged", err.getvalue())

    def test_the_qt_check_happens_before_the_backend_is_resolved(self):
        # Someone over SSH on a box with neither the daemon nor PyQt6 must be
        # told about the front end they asked for, not about a service that
        # would not have helped.
        with mock.patch.object(qt, "_import_qt", side_effect=ImportError("nope")), \
             mock.patch.object(cli, "_resolve_web_backend",
                               side_effect=AssertionError("must not be reached")), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--credentials", "/nonexistent", "gui"])
        self.assertEqual(code, 1)
        self.assertIn("PyQt6", err.getvalue())

    def test_the_flags_handed_to_a_web_daemon_carry_no_credentials(self):
        args = cli.build_parser().parse_args(
            ["--credentials", "/tmp/creds.json", "--socket", "/tmp/sock",
             "--backend", "fake", "--account", "acme", "--user", "ann",
             "--password", "hunter2", "gui"])
        argv = cli._web_argv(args)
        self.assertEqual(argv, ["--credentials", "/tmp/creds.json",
                                "--socket", "/tmp/sock", "--backend", "fake"])
        self.assertNotIn("hunter2", " ".join(argv))
        self.assertNotIn("ann", " ".join(argv))
        self.assertNotIn("acme", " ".join(argv))


class BrandingIconPathTests(unittest.TestCase):
    """Where the optional window icon is looked for -- decided without Qt.

    The icon itself is the user's own file (eCatcher's, in practice), never
    something this repository ships: see qt.py's branding-icon comment. This
    is only the lookup, which is why it is here rather than in the Qt-gated
    modules -- it must keep working, and keep being tested, on a box with no
    PyQt6 at all.
    """

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="catchfree-icon-tests-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.icons = os.path.join(self.home, "catchfree", "icons")
        os.makedirs(self.icons)
        # Every test in this class runs against a scratch XDG_CONFIG_HOME, and
        # with no override set: without this an ecatcher.png in the developer's
        # own ~/.config would decide the result.
        patcher = mock.patch.dict(os.environ,
                                  {"XDG_CONFIG_HOME": self.home},
                                  clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(qt.ICON_ENV, None)

    def write(self, path, text="not really an image, but a readable file"):
        with open(path, "w") as handle:
            handle.write(text)
        return path

    def test_nothing_configured_is_none_and_not_an_error(self):
        self.assertIsNone(qt.branding_icon_path())

    def test_a_file_in_the_config_directory_is_found(self):
        wanted = self.write(os.path.join(self.icons, "ecatcher.png"))
        self.assertEqual(qt.branding_icon_path(), wanted)

    def test_png_wins_over_ico_which_wins_over_svg(self):
        svg = self.write(os.path.join(self.icons, "ecatcher.svg"))
        self.assertEqual(qt.branding_icon_path(), svg)
        ico = self.write(os.path.join(self.icons, "ecatcher.ico"))
        self.assertEqual(qt.branding_icon_path(), ico)
        png = self.write(os.path.join(self.icons, "ecatcher.png"))
        self.assertEqual(qt.branding_icon_path(), png)

    def test_the_environment_override_outranks_the_config_directory(self):
        self.write(os.path.join(self.icons, "ecatcher.png"))
        elsewhere = self.write(os.path.join(self.home, "mine.png"))
        with mock.patch.dict(os.environ, {qt.ICON_ENV: elsewhere}):
            self.assertEqual(qt.branding_icon_path(), elsewhere)

    def test_an_override_pointing_at_nothing_falls_through_rather_than_raising(self):
        # --check reports this case in words; the lookup itself must not turn a
        # typo in an env var into a front end that will not start.
        fallback = self.write(os.path.join(self.icons, "ecatcher.png"))
        with mock.patch.dict(os.environ,
                             {qt.ICON_ENV: os.path.join(self.home, "absent.png")}):
            self.assertEqual(qt.branding_icon_path(), fallback)

    def test_a_directory_with_the_right_name_is_not_an_icon(self):
        os.makedirs(os.path.join(self.icons, "ecatcher.png"))
        self.assertIsNone(qt.branding_icon_path())

    def test_a_file_it_cannot_read_is_skipped(self):
        if os.geteuid() == 0:
            self.skipTest("root can read a 0o000 file")
        locked = self.write(os.path.join(self.icons, "ecatcher.png"))
        os.chmod(locked, 0o000)
        self.addCleanup(os.chmod, locked, 0o644)
        readable = self.write(os.path.join(self.icons, "ecatcher.ico"))
        self.assertEqual(qt.branding_icon_path(), readable)

    def test_the_candidate_list_is_what_check_shows_and_follows_the_override(self):
        # --check prints these when nothing was found, so they have to be the
        # real paths rather than a prettified description of them.
        self.assertEqual(qt.branding_icon_candidates(),
                         [os.path.join(self.icons, name) for name in qt.ICON_NAMES])
        with mock.patch.dict(os.environ, {qt.ICON_ENV: "/tmp/x.png"}):
            self.assertEqual(qt.branding_icon_candidates()[0], "/tmp/x.png")

    def test_the_lookup_needs_no_qt(self):
        # qt.py's whole contract is that it imports on a bare box; this
        # function is new to it and must not have quietly broken that.
        self.assertNotIn("PyQt6", sys.modules.get("catchfree.desktop.qt").__dict__)


class NoThirdPartyImportTests(unittest.TestCase):
    """`import catchfree.cli` must succeed with no Qt installed anywhere."""

    def _run(self, body):
        script = (
            "import sys\n"
            "class Blocker:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'PyQt6' or name.startswith('PyQt6.'):\n"
            "            raise ImportError(\"No module named 'PyQt6'\")\n"
            "        return None\n"
            "sys.meta_path.insert(0, Blocker())\n"
        ) + body
        return subprocess.run([sys.executable, "-c", script], cwd=REPO_ROOT,
                              capture_output=True, text=True, timeout=120)

    def test_the_cli_imports_and_still_lists_gui(self):
        done = self._run(
            "from catchfree import cli\n"
            "assert 'PyQt6' not in sys.modules\n"
            "import io\n"
            "buffer = io.StringIO()\n"
            "cli.build_parser().print_help(buffer)\n"
            "assert 'gui' in buffer.getvalue()\n"
            "print('ok')\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ok", done.stdout)

    def test_the_stdlib_only_desktop_modules_import_too(self):
        done = self._run(
            "from catchfree.desktop import qt, menu, fleet, logs, graph\n"
            "from catchfree import display\n"
            "assert 'PyQt6' not in sys.modules\n"
            "assert fleet.cell_text({'name': 'X'}, fleet.COL_NAME) == 'X'\n"
            "assert logs.split_log_line('no stamp') == ('', 'no stamp')\n"
            "assert display.format_bytes(None) == '-'\n"
            "assert graph.plot([(0.0, None)], now=0.0) == ([], None)\n"
            "print(qt.binding_version())\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("None", done.stdout)

    def test_gui_refuses_with_a_message_and_no_traceback(self):
        done = self._run(
            "from catchfree import cli\n"
            "sys.exit(cli.main(['--credentials', '/nonexistent', "
            "'--backend', 'fake', 'gui']))\n")
        self.assertEqual(done.returncode, 1)
        self.assertIn("PyQt6 is not installed", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_gui_check_reports_it_and_exits_one(self):
        done = self._run(
            "from catchfree import cli\n"
            "sys.exit(cli.main(['--credentials', '/nonexistent', 'gui', '--check']))\n")
        self.assertEqual(done.returncode, 1)
        self.assertIn("not installed", done.stdout)
        self.assertNotIn("Traceback", done.stderr)

    def test_every_other_subcommand_is_unaffected(self):
        done = self._run(
            "from catchfree import cli\n"
            "sys.exit(cli.main(['--credentials', '/nonexistent', '--account', 'a', "
            "'--user', 'u', '--password', 'p', '--backend', 'fake', 'list']))\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("MACHINE-042", done.stdout)

    def test_no_module_outside_the_desktop_package_imports_pyqt(self):
        # Prose about PyQt6 is fine and there is plenty of it -- an import
        # statement is what would break a bare server, so that is what this
        # looks for.
        offenders = []
        for root, dirs, files in os.walk(os.path.join(REPO_ROOT, "catchfree")):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                if os.path.basename(os.path.dirname(path)) == "desktop":
                    continue
                with open(path, "r", encoding="utf-8") as handle:
                    for number, line in enumerate(handle, 1):
                        stripped = line.strip()
                        if stripped.startswith(("import PyQt6", "from PyQt6")):
                            offenders.append("%s:%d" % (path, number))
        self.assertEqual(offenders, [])

    def test_the_only_pyqt_imports_at_module_scope_are_the_widget_modules(self):
        # qt.py is the door everything else goes through, so it must stay
        # importable with no Qt: its own PyQt6 imports live inside functions.
        # menu.py, fleet.py, logs.py and graph.py hold DECISIONS, and a
        # decision that needs a toolkit to be tested is a decision nobody
        # will test.
        for name in ("__init__.py", "qt.py", "menu.py", "fleet.py", "logs.py",
                     "graph.py"):
            path = os.path.join(REPO_ROOT, "catchfree", "desktop", name)
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith(("import PyQt6", "from PyQt6")):
                        self.fail("%s imports PyQt6 at module scope" % name)


if __name__ == "__main__":
    unittest.main()

"""The tray, driven for real against a QApplication.

Everything here runs under QT_QPA_PLATFORM=offscreen, forced in setUpModule
and then asserted -- a Qt test that quietly fell back to the session's real
platform would put an icon on the person's panel and, worse, would stop
testing the thing it exists to test: the offscreen plugin genuinely reports
`isSystemTrayAvailable()` false, which is how the "Qt runs but there is no
tray" path gets exercised on a machine that has a perfectly good tray.

Skipped whole when PyQt6 is absent, so the suite still runs on a bare box.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from io import StringIO
from unittest import mock

from catchfree.backend import FakeBackend
from catchfree.bridge import Bridge
from catchfree.backend import LoginResult
from catchfree.errors import Fault, Talk2MError, not_logged_in
from catchfree.session import Event, State

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

APP = None
QTimer = None
Qt = None
QSystemTrayIcon = None
QTest = None
QKeySequence = None
icon_module = None
note_module = None
qt_module = None
tray_module = None
CONFIG_HOME = None
PREVIOUS_CONFIG_HOME = None


def setUpModule():
    """Force the offscreen platform, then build the one QApplication.

    One per process: Qt allows exactly one QApplication, and unittest runs
    every module in the same interpreter.
    """
    global APP, QTimer, Qt, QSystemTrayIcon, QTest, QKeySequence
    global icon_module, note_module, qt_module, tray_module

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    try:
        from PyQt6.QtCore import QTimer as QtTimer
        from PyQt6.QtCore import Qt as QtNamespace
        from PyQt6.QtGui import QKeySequence as QtKeySequence
        from PyQt6.QtTest import QTest as QtTest
        from PyQt6.QtWidgets import QSystemTrayIcon as QtTrayIcon
    except ImportError:
        raise unittest.SkipTest("PyQt6 is not installed")

    from catchfree.desktop import icon as icon_mod
    from catchfree.desktop import note as note_mod
    from catchfree.desktop import qt as qt_mod
    from catchfree.desktop import tray as tray_mod

    QTimer = QtTimer
    Qt = QtNamespace
    QSystemTrayIcon = QtTrayIcon
    QTest = QtTest
    QKeySequence = QtKeySequence
    icon_module = icon_mod
    note_module = note_mod
    qt_module = qt_mod
    tray_module = tray_mod

    # tray.build() reads the recent-device list out of the settings file, and
    # a connect writes it back. That file is ~/.config/catchfree/config.json,
    # so the whole module is pointed at a temporary directory instead -- no
    # test in this project reads or writes a real home directory.
    #
    # BEFORE application(), not after. That call now looks under config_dir()
    # for a branding icon, so leaving the redirect until afterwards would let
    # a real ~/.config/catchfree/icons/ecatcher.png on the developer's machine
    # decide what this module's QApplication is wearing -- a test reading live
    # state outside the repository, which has produced a mystery failure here
    # before.
    global CONFIG_HOME, PREVIOUS_CONFIG_HOME
    CONFIG_HOME = tempfile.mkdtemp(prefix="catchfree-desktop-tests-")
    PREVIOUS_CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME")
    os.environ["XDG_CONFIG_HOME"] = CONFIG_HOME

    APP = qt_mod.application(argv=["catchfree-tests"])
    if APP.platformName() != "offscreen":
        raise unittest.SkipTest(
            "a QApplication already exists on the %r platform; refusing to draw "
            "on a real desktop" % APP.platformName())


def tearDownModule():
    _restore_env("XDG_CONFIG_HOME", PREVIOUS_CONFIG_HOME)
    if CONFIG_HOME:
        shutil.rmtree(CONFIG_HOME, ignore_errors=True)


def _restore_env(name, value):
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


def _preserve_signals(test_case):
    """Put back whatever SIGINT/SIGTERM/SIGUSR1 were before a test that calls
    tray_module.run() -- _wire_signals installs all three unconditionally
    (see that function's own docstring), so every test that reaches it needs
    to restore all three, not just SIGINT the way tests here did before
    SIGTERM/SIGUSR1 existed.
    """
    import signal
    for name in ("SIGINT", "SIGTERM", "SIGUSR1"):
        sig = getattr(signal, name, None)
        if sig is not None:
            test_case.addCleanup(signal.signal, sig, signal.getsignal(sig))


class DaemonBackend(FakeBackend):
    """A fake whose tunnel belongs to someone else, like ServiceBackend's does.

    `owns_tunnel = False` is the flag FakeBackend.release() already keys off
    (see its docstring): releasing a backend that does not own its tunnel ends
    nothing. The two guards below are the actual assertion of this file's most
    important test -- if quitting the tray ever reaches either of them, the
    test fails loudly rather than subtly.
    """

    owns_tunnel = False

    def __init__(self, **kwargs):
        FakeBackend.__init__(self, **kwargs)
        self.released = 0

    def release(self):
        self.released += 1
        FakeBackend.release(self)

    def disconnect(self):
        raise AssertionError("the tray must never drop a tunnel it does not own")

    def logout(self):
        raise AssertionError("the tray must never end the session")


class TrayTestCase(unittest.TestCase):
    """Shared plumbing: a real Tray over a real Bridge over a fake backend."""

    def build(self, backend=None, **kwargs):
        """A Tray over a real Bridge. No window unless the test asks for one.

        `with_window=False` by default so these tests stay about the tray:
        the window has its own file (tests/test_desktop_window.py), and the
        cases here that DO want one say so. self.window holds it either way.
        """
        backend = backend if backend is not None else FakeBackend(delay=0)
        kwargs.setdefault("opener", lambda url: self.opened.append(url))
        kwargs.setdefault("launcher", lambda: self.launched.append(True))
        kwargs.setdefault("with_window", False)
        tray, window = tray_module.build(backend, account="test-account",
                                         user="test-user",
                                         password="test-password", **kwargs)
        self.addCleanup(tray.shutdown)
        self.backend = backend
        self.window = window
        return tray

    def setUp(self):
        self.opened = []
        self.launched = []
        self.window = None
        # Every build() below writes its recent-device list through
        # Bridge.set_settings, which resolves ~/.config/catchfree/config.json.
        # CLAUDE.md's ground rules say a test never touches a real home
        # directory, so XDG_CONFIG_HOME is redirected for the whole case.
        self._config = tempfile.mkdtemp(prefix="catchfree-tray-test-")
        self.addCleanup(shutil.rmtree, self._config, True)
        previous = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self._config
        self.addCleanup(_restore_env, "XDG_CONFIG_HOME", previous)

    def settle(self, tray, rounds=2):
        """Let the worker finish and the GUI thread apply the results."""
        for _ in range(rounds):
            self.assertTrue(tray._worker.wait_idle(10.0), "worker did not go idle")
            APP.processEvents()

    def labels(self, tray):
        return [action.text() for action in tray._menu.actions()
                if action.isVisible() and not action.isSeparator()]


class MenuFromASnapshotTests(TrayTestCase):
    def test_an_idle_tray_offers_devices_and_nothing_to_disconnect(self):
        tray = self.build()
        tray.request_snapshot()
        self.settle(tray)
        labels = self.labels(tray)
        self.assertEqual(labels[0], "Not connected")
        self.assertNotIn("Disconnect", labels)
        self.assertIn("Open catchfree", labels)
        self.assertIn("Quit", labels)
        self.assertIn("MACHINE-042", labels)
        self.assertEqual(tray._state, "idle")

    def test_a_connected_snapshot_names_the_device_and_offers_disconnect(self):
        tray = self.build()
        self.backend.connect("LINE-3")
        tray.request_snapshot()
        self.settle(tray)
        labels = self.labels(tray)
        self.assertEqual(labels[0], "LINE-3")
        self.assertTrue(labels[1].startswith("up "), labels[1])
        self.assertIn("Disconnect", labels)
        self.assertEqual(tray._state, "connected")
        # The device already connected is not offered again.
        self.assertNotIn("LINE-3", labels[2:])

    def test_the_tooltip_says_the_same_thing_without_opening_the_menu(self):
        tray = self.build()
        self.backend.connect("OVEN-12")
        tray.request_snapshot()
        self.settle(tray)
        self.assertIn("OVEN-12", tray._tray.toolTip())

    def test_an_ampersand_in_a_device_name_does_not_become_a_mnemonic(self):
        devices = [{"id": 9, "name": "R&D line", "sn": "1904-0099",
                    "description": "", "lanIp": "10.0.0.1",
                    "subnetMask": "255.255.255.0", "online": True,
                    "lastSeenAge": 10, "connectedUsers": [],
                    "firmware": None,
                    "firmwareStatus": {"status": None, "statusText": None,
                                       "securityUpgradeAvailable": None}}]
        tray = self.build(FakeBackend(delay=0, devices=devices))
        tray.request_snapshot()
        self.settle(tray)
        self.assertIn("R&&D line", [a.text() for a in tray._recent_actions])

    def test_opening_the_menu_speeds_the_poll_up_and_closing_it_slows_it_down(self):
        tray = self.build()
        tray._menu_opened()
        self.assertEqual(tray._timer.interval(), tray_module.POLL_OPEN_MS)
        tray._menu_closed()
        self.assertEqual(tray._timer.interval(), tray_module.POLL_CLOSED_MS)

    def test_the_open_menu_recounts_uptime_with_no_round_trip(self):
        tray = self.build()
        self.backend.connect("LINE-3")
        tray.request_snapshot()
        self.settle(tray)
        first = self.labels(tray)[1]
        # Wind the tunnel's start back a minute; a tick must notice without
        # asking the daemon anything, which is what makes a 1 Hz refresh safe.
        tray._snapshot["status"]["since"] -= 60
        with mock.patch.object(tray, "request_snapshot",
                               side_effect=AssertionError("must not poll")):
            tray._refresh_menu()
        second = self.labels(tray)[1]
        self.assertNotEqual(first, second)
        self.assertIn("1:0", second)


class MenuChangesOnAnEventTests(TrayTestCase):
    def test_a_failure_event_moves_the_menu_with_no_snapshot_in_between(self):
        tray = self.build()
        tray.request_snapshot()
        self.settle(tray)
        self.assertEqual(self.labels(tray)[0], "Not connected")

        # Exactly what the daemon pushes, through the real Bridge pump and the
        # real queued signal -- not a direct call to the slot. Nothing here
        # calls snapshot(): during a connect the daemon would not answer one,
        # which is why the tray renders from the event alone.
        with mock.patch.object(tray, "request_snapshot",
                               side_effect=AssertionError("must not poll on an event")):
            tray._bridge._push(Event("tunnel", "fail", "openvpn exited", "code 1"))
            self._pump_until(lambda: tray._state == "failed")
        labels = self.labels(tray)
        self.assertEqual(labels[0], "Connection failed")
        self.assertEqual(labels[1], "openvpn exited")

    def test_a_fresh_attempt_clears_the_remembered_failure(self):
        tray = self.build()
        tray.request_snapshot()
        self.settle(tray)
        tray._bridge._push(Event("device", "fail", "the Ewon is offline", ""))
        self._pump_until(lambda: tray._state == "failed")
        first_step = tray._bridge.steps()[0]
        tray._bridge._push(Event(first_step, "start", "asking Talk2M", ""))
        self._pump_until(lambda: tray._state == "idle")
        self.assertEqual(self.labels(tray)[0], "Not connected")

    def test_clicking_a_device_connects_it_and_the_icon_follows(self):
        tray = self.build()
        tray.request_snapshot()
        self.settle(tray)
        row = next(a for a in tray._recent_actions if a.isVisible())
        name = row.text()
        row.trigger()
        APP.processEvents()
        # Pending: submitted, nothing back yet, and the icon already says so.
        self.assertEqual(tray._state, "connecting")
        self.assertEqual(self.labels(tray)[0], "Connecting to %s" % name)
        self.settle(tray, rounds=3)
        self.assertEqual(tray._state, "connected")
        self.assertEqual(self.labels(tray)[0], name)
        self.assertIn("Disconnect", self.labels(tray))

    def test_disconnect_puts_it_back_and_never_appears_when_idle(self):
        tray = self.build()
        self.backend.connect("LINE-3")
        tray.request_snapshot()
        self.settle(tray)
        self.assertIn("Disconnect", self.labels(tray))
        tray.disconnect_device()
        self.settle(tray, rounds=3)
        self.assertEqual(tray._state, "idle")
        self.assertNotIn("Disconnect", self.labels(tray))

    def _pump_until(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            APP.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        self.fail("the GUI never reached the expected state")


class QuitLeavesTheTunnelAloneTests(TrayTestCase):
    def test_quit_releases_the_backend_and_never_disconnects_or_logs_out(self):
        backend = DaemonBackend(delay=0)
        tray = self.build(backend)
        backend.connect("LINE-3")
        tray.request_snapshot()
        self.settle(tray)
        self.assertEqual(tray._state, "connected")

        with mock.patch.object(APP, "quit") as quit_called:
            tray.quit()
        self.assertTrue(quit_called.called)
        # DaemonBackend.disconnect and .logout raise AssertionError; getting
        # here at all is the assertion. The tunnel is still up afterwards.
        self.assertEqual(backend.released, 1)
        self.assertEqual(backend.status()["state"], State.CONNECTED)

    def test_shutdown_is_idempotent_and_run_can_call_it_after_quit(self):
        backend = DaemonBackend(delay=0)
        tray = self.build(backend)
        backend.connect("LINE-3")
        with mock.patch.object(APP, "quit"):
            tray.quit()
        tray.shutdown()
        tray.shutdown()
        self.assertEqual(backend.released, 1)
        self.assertEqual(backend.status()["state"], State.CONNECTED)

    def test_the_pump_thread_is_stopped_so_nothing_is_left_running(self):
        tray = self.build(DaemonBackend(delay=0))
        pump = tray._bridge._pump
        with mock.patch.object(APP, "quit"):
            tray.quit()
        pump.join(3.0)
        self.assertFalse(pump.is_alive())


class RunUntilQuitTests(unittest.TestCase):
    """run() end to end: a real event loop, a real Quit, a real teardown.

    `tray_available` is forced True here and nowhere else in this file: the
    offscreen platform genuinely says no (which is what NoTrayInThisSessionTests
    is for), and this is the only way to exercise everything on the other side
    of that gate without a real desktop.
    """

    def _quit_after(self, trays, delay=50):
        real_build = tray_module.build

        def capture(*args, **kwargs):
            tray, window = real_build(*args, **kwargs)
            trays.append(tray)
            quit_action = next(a for a in tray._menu.actions() if a.text() == "Quit")
            QTimer.singleShot(delay, quit_action.trigger)
            return tray, window

        return capture

    def test_the_event_loop_runs_until_quit_and_the_tunnel_is_still_up(self):
        backend = DaemonBackend(delay=0)
        backend.login("acme", "ann", "secret")
        backend.connect("LINE-3")
        # run() installs a SIGINT handler; put unittest's back afterwards.
        import signal
        _preserve_signals(self)

        trays = []
        with mock.patch.object(qt_module, "tray_available", return_value=True), \
             mock.patch.object(tray_module, "build", self._quit_after(trays)):
            code = tray_module.run(backend, account="acme", user="ann",
                                   password="secret")
        self.assertEqual(code, 0)
        self.assertEqual(len(trays), 1)
        # DaemonBackend.disconnect and .logout raise; reaching here is the test.
        self.assertEqual(backend.status()["state"], State.CONNECTED)
        # Bridge._stop_pump clears its own handle once the thread is gone.
        self.assertIsNone(trays[0]._bridge._pump)

    def test_ctrl_c_quits_the_same_way(self):
        backend = DaemonBackend(delay=0)
        backend.login("acme", "ann", "secret")
        backend.connect("OVEN-12")
        import signal
        _preserve_signals(self)

        trays = []
        real_build = tray_module.build

        def capture(*args, **kwargs):
            tray, window = real_build(*args, **kwargs)
            trays.append(tray)
            # Straight at this process, the way a terminal's Ctrl-C arrives.
            # It only takes effect because run() also starts a timer that lets
            # the interpreter run while Qt's C++ loop is in charge.
            QTimer.singleShot(50, lambda: os.kill(os.getpid(), signal.SIGINT))
            return tray, window

        with mock.patch.object(qt_module, "tray_available", return_value=True), \
             mock.patch.object(tray_module, "build", capture):
            code = tray_module.run(backend, account="acme", user="ann",
                                   password="secret")
        self.assertEqual(code, 0)
        self.assertEqual(backend.status()["state"], State.CONNECTED)

    def test_sigterm_quits_the_same_way(self):
        # `catchfree gui --stop`, from another terminal, is a SIGTERM at this
        # process -- see cli.py's cmd_gui_stop. Same mechanism as Ctrl-C
        # (_wire_signals wires both to Tray.quit()), so this only has to prove
        # SIGTERM specifically reaches it.
        backend = DaemonBackend(delay=0)
        backend.login("acme", "ann", "secret")
        backend.connect("OVEN-12")
        import signal
        _preserve_signals(self)

        real_build = tray_module.build

        def capture(*args, **kwargs):
            tray, window = real_build(*args, **kwargs)
            QTimer.singleShot(50, lambda: os.kill(os.getpid(), signal.SIGTERM))
            return tray, window

        with mock.patch.object(qt_module, "tray_available", return_value=True), \
             mock.patch.object(tray_module, "build", capture):
            code = tray_module.run(backend, account="acme", user="ann",
                                   password="secret")
        self.assertEqual(code, 0)
        self.assertEqual(backend.status()["state"], State.CONNECTED)

    def test_sigusr1_raises_the_window_without_quitting(self):
        # `catchfree gui --open`, from another terminal, is a SIGUSR1 at this
        # process -- see cli.py's cmd_gui_open. The window is checked for
        # visibility from a second timer INSIDE the still-running event loop,
        # not after run() returns: by then Tray.shutdown() has already hidden
        # it again, which would make this pass for the wrong reason.
        backend = DaemonBackend(delay=0)
        backend.login("acme", "ann", "secret")
        import signal
        _preserve_signals(self)

        windows = []
        observed = []
        real_build = tray_module.build

        def capture(*args, **kwargs):
            tray, window = real_build(*args, **kwargs)
            windows.append(window)
            self.assertFalse(window.isVisible())
            QTimer.singleShot(50, lambda: os.kill(os.getpid(), signal.SIGUSR1))
            QTimer.singleShot(200, lambda: observed.append(window.isVisible()))
            QTimer.singleShot(250, lambda: os.kill(os.getpid(), signal.SIGTERM))
            return tray, window

        with mock.patch.object(qt_module, "tray_available", return_value=True), \
             mock.patch.object(tray_module, "build", capture):
            code = tray_module.run(backend, account="acme", user="ann",
                                   password="secret")
        self.assertEqual(code, 0)
        self.assertEqual(observed, [True], "SIGUSR1 did not raise the window")

    def test_ready_is_called_with_the_tray_before_the_event_loop_blocks(self):
        # This is cli.py's hook for publishing the pid (--foreground) or
        # reporting readiness down a pipe (the background default) -- see
        # cmd_gui_foreground/_gui_child. It has to run after the icon/window
        # are up and the signal handlers are wired (a caller publishing a pid
        # must never race the handler that is supposed to answer a signal
        # sent to it), and it must not block run() from returning once quit
        # actually happens.
        backend = DaemonBackend(delay=0)
        backend.login("acme", "ann", "secret")
        _preserve_signals(self)

        seen = {}
        real_build = tray_module.build

        def capture(*args, **kwargs):
            tray, window = real_build(*args, **kwargs)
            QTimer.singleShot(50, tray.quit)
            return tray, window

        def ready(tray):
            seen["tray"] = tray
            seen["quit_still_pending"] = not tray._closed

        with mock.patch.object(qt_module, "tray_available", return_value=True), \
             mock.patch.object(tray_module, "build", capture):
            code = tray_module.run(backend, account="acme", user="ann",
                                   password="secret", ready=ready)
        self.assertEqual(code, 0)
        self.assertIn("tray", seen)
        self.assertTrue(seen["quit_still_pending"])


class ThreadCrossingTests(TrayTestCase):
    def test_the_widget_touching_slot_runs_on_the_gui_thread_not_the_emitter(self):
        tray = self.build()
        gui_thread = threading.get_ident()
        ran_on = []
        original = tray._refresh_menu

        def recording():
            ran_on.append(threading.get_ident())
            return original()

        tray._refresh_menu = recording

        emitted_on = []

        def emit():
            emitted_on.append(threading.get_ident())
            # The exact call Bridge's pump thread makes.
            tray._relay.post({"step": "tunnel", "status": "ok",
                              "message": "up", "detail": ""})

        thread = threading.Thread(target=emit)
        thread.start()
        thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertNotEqual(emitted_on[0], gui_thread)

        # THE PROOF THAT THE CONNECTION IS QUEUED: the emitting thread has
        # already finished, and the slot has still not run. A direct
        # connection would have run it inside emit(), on that thread.
        self.assertEqual(ran_on, [])

        APP.processEvents()
        self.assertEqual(ran_on, [gui_thread])

    def test_the_worker_result_crosses_the_same_way(self):
        tray = self.build()
        gui_thread = threading.get_ident()
        seen = []
        tray._worker.done.connect(
            lambda _tag, _result: seen.append(threading.get_ident()),
            Qt.ConnectionType.QueuedConnection)
        ran_on = []
        tray._worker.submit("probe", lambda: ran_on.append(threading.get_ident()))
        self.assertTrue(tray._worker.wait_idle(5.0))
        self.assertNotEqual(ran_on, [gui_thread])
        APP.processEvents()
        self.assertEqual(seen, [gui_thread])

    def test_the_connections_are_declared_queued_not_left_to_auto(self):
        # Read from the source rather than from Qt, which does not expose a
        # connection's type: the risk this guards against is someone changing
        # it to AutoConnection, where thread affinity decides per emit.
        with open(os.path.join(REPO_ROOT, "catchfree", "desktop", "tray.py"),
                  "r", encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn("self._relay.event.connect(self._on_event, "
                      "Qt.ConnectionType.QueuedConnection)", source)
        self.assertIn("self._worker.done.connect(self._on_worker_done, "
                      "Qt.ConnectionType.QueuedConnection)", source)


class TheCallbackNeverDisturbsThePumpTests(unittest.TestCase):
    """bridge.py's pump thread ultimately feeds from openvpn's stdout.

    Whatever the GUI does with an event -- take half a second over it, or
    raise -- must not reach back into that thread. These build the Bridge by
    hand rather than through tray.build(), because what is under test is the
    callback itself, not the tray around it.
    """

    def test_a_slow_gui_thread_never_holds_the_pump_up(self):
        relay = tray_module.EventRelay()
        arrived = []
        relay.event.connect(lambda payload: (time.sleep(0.05), arrived.append(payload)),
                            Qt.ConnectionType.QueuedConnection)

        posted = []

        def on_event(payload):
            relay.post(payload)
            posted.append(payload)

        backend = FakeBackend(delay=0)
        bridge = Bridge(backend, on_event=on_event)
        self.addCleanup(bridge.close)

        start = time.monotonic()
        # _push is the producer entry point the backend's own event thread
        # calls; going through it is the point, not around it.
        for index in range(10):
            bridge._push(Event("log", "start", "line %d" % index, ""))
        deadline = time.monotonic() + 5.0
        while len(posted) < 10 and time.monotonic() < deadline:
            time.sleep(0.005)
        elapsed = time.monotonic() - start

        self.assertEqual(len(posted), 10)
        # Ten events at 0.05s of GUI work each is half a second if the emit
        # blocked on the slot. It must not.
        self.assertLess(elapsed, 0.25, "the pump waited for the GUI thread")
        self.assertEqual(arrived, [], "the slot ran without an event loop")
        APP.processEvents()
        self.assertEqual(len(arrived), 10)

    def test_a_raising_slot_is_contained_and_the_pump_survives_it(self):
        backend = FakeBackend(delay=0)
        relay = tray_module.EventRelay()
        worker = tray_module.Worker()
        bridge = Bridge(backend, on_event=relay.post)
        tray = tray_module.Tray(bridge, relay, worker)
        self.addCleanup(tray.shutdown)

        boom = mock.Mock(side_effect=RuntimeError("the menu blew up"))
        tray._refresh_menu = boom

        err = StringIO()
        with redirect_stderr(err):
            bridge._push(Event("tunnel", "fail", "openvpn exited", ""))
            deadline = time.monotonic() + 5.0
            while not boom.called and time.monotonic() < deadline:
                APP.processEvents()
                time.sleep(0.005)
        self.assertTrue(boom.called)
        self.assertIn("warning: tray: event", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

        # The pump thread is still there, and still delivering.
        self.assertTrue(bridge._pump.is_alive())
        seen = []
        tray._refresh_menu = lambda: seen.append(True)
        bridge._push(Event("route", "ok", "10.0.0.0/24 via gw", ""))
        deadline = time.monotonic() + 5.0
        while not seen and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.005)
        self.assertTrue(seen)

    def test_a_worker_call_that_raises_does_not_kill_the_worker(self):
        worker = tray_module.Worker()
        self.addCleanup(worker.stop)
        results = []
        worker.done.connect(lambda tag, result: results.append((tag, result)),
                            Qt.ConnectionType.QueuedConnection)
        worker.submit("boom", lambda: (_ for _ in ()).throw(ValueError("nope")))
        worker.submit("fine", lambda: "answer")
        self.assertTrue(worker.wait_idle(5.0))
        APP.processEvents()
        self.assertEqual(len(results), 2)
        self.assertIsInstance(results[0][1], ValueError)
        self.assertEqual(results[1], ("fine", "answer"))


class OpenTheWebUiTests(TrayTestCase):
    def test_an_already_running_server_is_reused_never_restarted(self):
        record = {"origin": "http://127.0.0.1:4242", "token": "tok", "pid": 1}
        tray = self.build()
        with mock.patch("catchfree.web.urlfile.find_running", return_value=record):
            tray._open_web()
            self.settle(tray)
        self.assertEqual(self.launched, [])
        self.assertEqual(self.opened, ["http://127.0.0.1:4242/?t=tok"])

    def test_one_is_started_when_there_is_none(self):
        record = {"origin": "http://127.0.0.1:4243", "token": "t2", "pid": 2}
        answers = [None, record]
        tray = self.build()
        with mock.patch("catchfree.web.urlfile.find_running",
                        side_effect=lambda: answers.pop(0)):
            tray._open_web()
            self.settle(tray)
        self.assertEqual(self.launched, [True])
        self.assertEqual(self.opened, ["http://127.0.0.1:4243/?t=t2"])

    def test_a_server_that_will_not_start_says_so_and_opens_nothing(self):
        tray = self.build()
        with mock.patch("catchfree.web.urlfile.find_running", return_value=None), \
             mock.patch.object(tray._tray, "showMessage") as notified:
            tray._open_web()
            self.settle(tray)
        self.assertEqual(self.opened, [])
        self.assertTrue(notified.called)

    def test_the_windows_gateway_link_reaches_the_browser_opener(self):
        # The device's own web page, not this client's. It goes straight to
        # the opener: _open_web would find or start a catchfree web server
        # first, which has nothing to do with opening an Ewon.
        self.build(with_window=True)
        self.window.device_page_requested.emit("http://10.219.12.30")
        APP.processEvents()
        self.assertEqual(self.opened, ["http://10.219.12.30"])
        self.assertEqual(self.launched, [])


class LaunchWebDaemonTests(unittest.TestCase):
    """`_launch_web_daemon`'s own argv -- the one thing the tests above
    cannot see, because TrayTestCase.build() always stubs `launcher`. Real
    regression: this call used to say `["web", "--daemon", "--no-browser"]`,
    and once --daemon stopped being a flag at all (backgrounding is the
    default now -- see cli.py's build_parser/cmd_web) that argv became an
    unrecognized argument, which argparse answers with exit(2) and nothing
    started. Clicking "Open catchfree" with no server running would then
    fail silently (subprocess.run's own check=False swallows the exit code)
    and land on the "could not start the web UI" notification.
    """

    def test_the_argv_is_web_with_no_daemon_flag(self):
        captured = {}

        def fake_run(command, **kwargs):
            captured["command"] = command
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(tray_module.subprocess, "run", side_effect=fake_run):
            tray_module._launch_web_daemon(["--backend", "fake"])
        command = captured["command"]
        self.assertNotIn("--daemon", command)
        self.assertIn("web", command)
        self.assertIn("--no-browser", command)

    def test_the_argv_actually_parses_against_the_real_cli(self):
        # The strongest guard against this regression: hand the exact argv
        # this function builds to the real parser and prove it does not
        # raise SystemExit, the same way a genuinely unrecognized flag would.
        from catchfree import cli as cli_module

        captured = {}

        def fake_run(command, **kwargs):
            captured["command"] = command
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(tray_module.subprocess, "run", side_effect=fake_run):
            tray_module._launch_web_daemon(["--backend", "fake"])
        # Strip the interpreter and "-m catchfree" -- what a real invocation
        # of this program would see as its own argv.
        program_args = captured["command"][3:]
        args = cli_module.build_parser().parse_args(program_args)
        self.assertEqual(args.cmd, "web")
        self.assertFalse(args.foreground)
        self.assertFalse(args.open)
        self.assertFalse(args.stop)
        self.assertTrue(args.no_browser)


class WindowIconTests(unittest.TestCase):
    """The optional branding icon: the window's, never the tray's.

    The user's own file (eCatcher's, in practice) -- nothing here ships an
    image, so the fixtures are painted by Qt and saved, which also means the
    "valid PNG" case is a real PNG rather than a blob someone has to trust.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="catchfree-window-icon-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        # setUpModule already points XDG_CONFIG_HOME at a scratch directory,
        # so nothing here can see a real ~/.config/catchfree/icons.
        os.environ.pop(qt_module.ICON_ENV, None)

    def _png(self, name="good.png"):
        from PyQt6.QtGui import QPixmap
        path = os.path.join(self.dir, name)
        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.red)
        self.assertTrue(pixmap.save(path, "PNG"))
        return path

    def test_no_file_configured_is_none(self):
        self.assertIsNone(icon_module.window_icon())

    def test_a_real_png_loads(self):
        with mock.patch.dict(os.environ, {qt_module.ICON_ENV: self._png()}):
            loaded = icon_module.window_icon()
        self.assertIsNotNone(loaded)
        self.assertFalse(loaded.isNull())
        self.assertTrue(loaded.availableSizes())

    def test_a_file_qt_cannot_decode_is_refused_rather_than_set_blank(self):
        # QIcon does not raise or return None for a corrupt file -- it hands
        # back an ordinary QIcon that draws nothing. Setting that on a window
        # is worse than setting none: the icon is blank and nothing anywhere
        # says why.
        broken = os.path.join(self.dir, "broken.png")
        with open(broken, "w") as handle:
            handle.write("this is not a PNG")
        with mock.patch.dict(os.environ, {qt_module.ICON_ENV: broken}):
            self.assertIsNone(icon_module.window_icon())

    def test_an_empty_file_is_refused_too(self):
        empty = os.path.join(self.dir, "empty.png")
        open(empty, "w").close()
        with mock.patch.dict(os.environ, {qt_module.ICON_ENV: empty}):
            self.assertIsNone(icon_module.window_icon())

    def test_the_tray_icon_is_still_painted_and_still_carries_state(self):
        # The point of the whole design: a branding icon changes the window,
        # and must not reach the tray, whose shape and colour ARE the state.
        with mock.patch.dict(os.environ, {qt_module.ICON_ENV: self._png()}):
            connected = icon_module.icon("connected", dark=True)
            idle = icon_module.icon("idle", dark=True)
            branding = icon_module.window_icon()
        self.assertIsNotNone(branding)
        for state_icon in (connected, idle):
            self.assertFalse(state_icon.isNull())
        # Painted, so the two states still differ pixel for pixel -- a shared
        # branding image would make them identical.
        self.assertNotEqual(
            icon_module.paint("connected", 32, True).toImage(),
            icon_module.paint("idle", 32, True).toImage())

    def test_check_names_the_file_it_found(self):
        stream = StringIO()
        with mock.patch.dict(os.environ, {qt_module.ICON_ENV: self._png()}):
            code = qt_module.check(out=stream)
        self.assertEqual(code, 0)
        self.assertIn("window icon", stream.getvalue())
        self.assertIn("good.png", stream.getvalue())

    def test_check_says_so_when_an_override_resolves_to_nothing(self):
        stream = StringIO()
        missing = os.path.join(self.dir, "not-there.png")
        with mock.patch.dict(os.environ, {qt_module.ICON_ENV: missing}):
            code = qt_module.check(out=stream)
        self.assertEqual(code, 0, "a missing icon must never be a blocker")
        self.assertIn("not a readable file", stream.getvalue())

    def test_check_says_so_when_the_file_cannot_be_decoded(self):
        stream = StringIO()
        broken = os.path.join(self.dir, "broken.png")
        with open(broken, "w") as handle:
            handle.write("nope")
        with mock.patch.dict(os.environ, {qt_module.ICON_ENV: broken}):
            code = qt_module.check(out=stream)
        self.assertEqual(code, 0)
        self.assertIn("could not decode it", stream.getvalue())


class IconTests(unittest.TestCase):
    def _pixel(self, pixmap, x, y):
        return pixmap.toImage().pixelColor(x, y)

    def test_every_state_paints_something(self):
        for state in ("connected", "connecting", "idle", "failed"):
            pixmap = icon_module.paint(state, 32, dark=True)
            self.assertFalse(pixmap.isNull(), state)
            self.assertEqual(pixmap.width(), 32)

    def test_the_settled_states_are_filled_in_their_palette_colour(self):
        for state in ("connected", "failed"):
            for dark in (True, False):
                pixmap = icon_module.paint(state, 32, dark)
                # Off the punched bar, and well inside the disc.
                colour = self._pixel(pixmap, 16, 8)
                expected = icon_module.state_color(state, dark)
                self.assertEqual(colour.name(), expected.name(), (state, dark))

    def test_a_failure_is_told_from_a_connection_by_shape_not_only_colour(self):
        connected = icon_module.paint("connected", 32, dark=True)
        failed = icon_module.paint("failed", 32, dark=True)
        self.assertGreater(self._pixel(connected, 16, 16).alpha(), 0)
        # The bar is punched through, so it reads on a panel of any colour.
        self.assertEqual(self._pixel(failed, 16, 16).alpha(), 0)

    def test_the_pending_and_absent_states_are_hollow(self):
        for state in ("connecting", "idle"):
            pixmap = icon_module.paint(state, 32, dark=True)
            self.assertEqual(self._pixel(pixmap, 16, 16).alpha(), 0, state)

    def test_the_two_palettes_are_the_web_uis_own(self):
        self.assertEqual(icon_module.DARK["connected"], "#4cc38a")
        self.assertEqual(icon_module.DARK["connecting"], "#e0a13a")
        self.assertEqual(icon_module.DARK["failed"], "#e5615a")
        self.assertEqual(icon_module.LIGHT["connected"], "#1a7f52")
        self.assertEqual(icon_module.LIGHT["connecting"], "#8a5a05")
        self.assertEqual(icon_module.LIGHT["failed"], "#c33a33")

    def test_the_palette_follows_the_session_and_the_two_differ(self):
        self.assertNotEqual(icon_module.state_color("connected", True).name(),
                            icon_module.state_color("connected", False).name())
        # The offscreen platform's palette is a light one, and is_dark says so
        # without needing a colour scheme the plugin does not report.
        self.assertFalse(icon_module.is_dark(APP))

    def test_an_unknown_state_is_grey_rather_than_an_exception(self):
        self.assertEqual(icon_module.state_color("nonsense", True).name(),
                         icon_module.state_color("idle", True).name())

    def test_the_icon_carries_every_size_a_panel_might_ask_for(self):
        result = icon_module.icon("connected", dark=True)
        for size in icon_module.SIZES:
            self.assertFalse(result.pixmap(size, size).isNull(), size)


class NoTrayInThisSessionTests(unittest.TestCase):
    """Mode 3, against a platform that genuinely has no tray.

    This used to be a refusal, because the tray was the whole front end and a
    process with neither an icon nor a window is invisible and unkillable from
    the desktop. The fleet window removed that objection, so every assertion
    here is the other way round now: it runs, it says so, and it is quittable.
    """

    def setUp(self):
        self._config = tempfile.mkdtemp(prefix="catchfree-notray-test-")
        self.addCleanup(shutil.rmtree, self._config, True)
        previous = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self._config
        self.addCleanup(_restore_env, "XDG_CONFIG_HOME", previous)

    def test_the_offscreen_platform_really_does_report_no_tray(self):
        self.assertEqual(APP.platformName(), "offscreen")
        self.assertFalse(qt_module.tray_available())

    def test_run_opens_the_window_instead_of_refusing(self):
        import signal

        _preserve_signals(self)
        backend = DaemonBackend(delay=0)
        backend.login("acme", "ann", "secret")
        seen = {}
        real_build = tray_module.build

        def capture(*args, **kwargs):
            tray, window = real_build(*args, **kwargs)
            seen["tray"] = tray
            seen["window"] = window
            # Quit the way mode 3 forces someone to: from the window itself.
            # There is no icon and no menu to do it from, which is the whole
            # condition attached to opening the window without a tray.
            QTimer.singleShot(50, window.quit_requested.emit)
            return tray, window

        err = StringIO()
        with mock.patch.object(tray_module, "build", capture), redirect_stderr(err):
            code = tray_module.run(backend, account="acme", user="ann",
                                   password="secret")
        self.assertEqual(code, 0)
        self.assertIn("no system tray", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        # The window was shown, and the icon was not.
        self.assertFalse(seen["tray"]._tray.isVisible())
        # Closing it in this mode quits rather than hides -- there would
        # otherwise be nothing on screen and no way back.
        self.assertFalse(seen["window"]._hide_on_close)

    def test_check_reports_binding_display_and_tray_and_exits_zero(self):
        out = StringIO()
        code = qt_module.check(out=out)
        text = out.getvalue()
        # Zero, not one: a missing tray costs the icon and nothing else now,
        # and a script gating on --check must not refuse a front end that runs.
        self.assertEqual(code, 0)
        self.assertIn("PyQt6", text)
        self.assertIn("display       offscreen", text)
        self.assertIn("system tray   not available", text)
        self.assertIn("Ctrl+Q", text)


class QtCannotStartTests(unittest.TestCase):
    """Mode 2, in a child process, because Qt's answer to it is abort().

    A platform plugin that will not load is a qFatal: no Python exception, a
    core dump and exit 134. The guard in qt.py turns that into one line and an
    ordinary exit status, and the only way to prove it is to let it happen.
    """

    def _env(self, platform):
        """The child's environment: a broken platform, and NOBODY ELSE'S RUNTIME DIR.

        XDG_RUNTIME_DIR is thrown away and replaced with an empty directory,
        which matters for the whole-command test below: `catchfree gui` asks
        urlfile.find_running_gui() whether a gui is already up before it does
        anything else, and inheriting the real one means the child finds --
        and reports on -- whatever `catchfree gui` the person running this
        suite happens to have on their own desktop. It then exits with "already
        running" and never reaches the Qt failure this class exists to test.
        The same trap test_desktop.py's setUpModule already avoids, one file
        over.
        """
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = platform
        runtime = tempfile.mkdtemp(prefix="catchfree-qt-fail-tests-")
        self.addCleanup(shutil.rmtree, runtime, True)
        env["XDG_RUNTIME_DIR"] = runtime
        return env

    def _run(self, platform):
        return subprocess.run(
            [sys.executable, "-c",
             "from catchfree.desktop import qt; qt.application(); print('started')"],
            cwd=REPO_ROOT, env=self._env(platform), capture_output=True,
            text=True, timeout=120)

    def test_a_missing_platform_plugin_exits_cleanly_with_advice(self):
        done = self._run("no-such-platform")
        # A clean status, not signal 6 (returncode -6, or 134 through a shell),
        # which is what an uncaught qFatal gives.
        self.assertEqual(done.returncode, qt_module.EXIT_UNAVAILABLE,
                         "expected a clean exit, got %r" % done.returncode)
        self.assertIn("no platform plugin would load", done.stderr)
        self.assertIn("catchfree web", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        self.assertNotIn("started", done.stdout)

    def test_it_does_not_claim_there_is_no_display_when_there_is_one(self):
        # The environment check already passed here -- DISPLAY/WAYLAND_DISPLAY
        # are set in this session -- so this is a plugin problem, and saying
        # "there is no display" would send someone after the wrong thing.
        done = self._run("no-such-platform")
        self.assertNotIn("there is no display", done.stderr)

    def test_qts_own_four_line_diagnostic_does_not_reach_the_user(self):
        done = self._run("no-such-platform")
        self.assertNotIn("Reinstalling the application may fix this problem",
                         done.stderr)
        # One quoted line of Qt's own words is kept, because it names the
        # plugin that failed and nothing else here can.
        self.assertIn("Qt said:", done.stderr)

    def test_the_same_happens_through_the_command_itself(self):
        done = subprocess.run(
            [sys.executable, "-m", "catchfree", "--credentials", "/nonexistent",
             "--backend", "fake", "gui"],
            cwd=REPO_ROOT, env=self._env("no-such-platform"),
            capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 1)
        self.assertIn("catchfree web", done.stderr)
        self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()


class LeftClickOpensTests(TrayTestCase):
    """A panel icon that answers only a right click reads as a broken one.

    Left click is what anyone tries first, and every other icon on a Plasma
    panel opens its thing when you do. Qt reports the right click as Context
    and raises the menu itself, so acting on anything but Trigger would raise
    a window at the same instant the menu appeared.

    WHAT IT OPENS CHANGED when the fleet window landed: the window, not the
    browser. `Open catchfree` on the menu still opens the browser, which is
    what tray.py's own comment said should happen the moment there was a
    window to raise.

    find_running is stubbed for every test here, as it is in OpenTheWebUiTests
    above. Without it these read $XDG_RUNTIME_DIR/catchfree/web.json -- the
    record of the RUNNING SERVER BELONGING TO WHOEVER IS AT THIS MACHINE. That
    is not hypothetical: these tests passed for an afternoon because they found
    the developer's own live `catchfree web --daemon`, and a concurrent agent
    reported the resulting flakiness as a mystery collision. On a machine with
    no server running the same path falls through to the launcher and would
    start a real one from a unit test.

    The rule, so it is not re-learned: a test must never be able to see, or act
    on, a server the developer is actually using.
    """

    RECORD = {"origin": "http://127.0.0.1:4244", "token": "tok", "pid": 1}

    def setUp(self):
        TrayTestCase.setUp(self)
        patcher = mock.patch("catchfree.web.urlfile.find_running",
                             return_value=self.RECORD)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_left_click_raises_the_window_and_opens_no_browser(self):
        # Emitted on the signal, not by calling the handler: the bug this
        # guards against was that nothing was connected to it, which a direct
        # call cannot see.
        tray = self.build(with_window=True)
        self.settle(tray)
        self.assertFalse(self.window.isVisible())
        tray._tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
        self.settle(tray)
        self.assertTrue(self.window.isVisible(), "a left click raised nothing")
        self.assertEqual(self.opened, [], "a left click opened a browser")

    def test_a_tray_with_no_window_still_falls_back_to_the_browser(self):
        tray = self.build()
        self.settle(tray)
        tray._tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
        self.settle(tray)
        self.assertEqual(len(self.opened), 1)

    def test_the_menu_still_opens_the_browser(self):
        tray = self.build(with_window=True)
        self.settle(tray)
        action = next(a for a in tray._menu.actions() if a.text() == "Open catchfree")
        action.trigger()
        self.settle(tray)
        self.assertEqual(len(self.opened), 1)
        self.assertFalse(self.window.isVisible())

    def test_right_click_opens_nothing(self):
        # Qt pops the context menu on its own; raising a window too would be
        # two things happening for one click.
        tray = self.build(with_window=True)
        self.settle(tray)
        tray._on_activated(QSystemTrayIcon.ActivationReason.Context)
        self.settle(tray)
        self.assertEqual(self.opened, [])
        self.assertFalse(self.window.isVisible())

    def test_middle_click_opens_nothing(self):
        # Middle click on a panel is "close" as often as it is anything else;
        # it is left alone deliberately rather than by omission.
        tray = self.build()
        self.settle(tray)
        tray._on_activated(QSystemTrayIcon.ActivationReason.MiddleClick)
        self.settle(tray)
        self.assertEqual(self.opened, [])

    def test_the_signal_is_actually_connected(self):
        # The bug this fixes was not a wrong handler, it was no handler: the
        # activated signal had nothing attached, so the icon sat there.
        tray = self.build()
        self.assertTrue(tray._tray.receivers(tray._tray.activated) > 0,
                        "nothing is connected to activated")


class ExpiringBackend(FakeBackend):
    """A fake whose session can die under the tray, the way the daemon's does.

    stats() is owner-only on the daemon, so behind a real ServiceBackend it is
    the poll that first notices a restarted or reaped session; this mirrors
    that. Every login() is recorded -- the arguments, never just a count -- so
    a test can prove what the tray asked for and how often.
    """

    def __init__(self, **kwargs):
        FakeBackend.__init__(self, delay=0, **kwargs)
        self.logins = []
        self.refuse = None        # a Fault to refuse every login with, or None
        self.two_step = False     # answer the next login with an SMS demand

    def login(self, account, user, password, sms_code=None, send_sms=False):
        self.logins.append((account, user, password, sms_code, send_sms))
        if self.refuse is not None:
            raise Talk2MError(self.refuse.message, fault=self.refuse)
        if self.two_step:
            return LoginResult("two_step_required", [], {"primaryPhoneNumberTail": "42"})
        return FakeBackend.login(self, account, user, password,
                                 sms_code=sms_code, send_sms=send_sms)

    def stats(self):
        if not self._logged_in:
            raise not_logged_in()
        return FakeBackend.stats(self)

    def expire(self):
        self._logged_in = False


STORED = ("test-account", "test-user", "stored-password")


class ReloginTests(TrayTestCase):
    """A session that ends under a running tray is logged in again, by itself.

    The bug: `catchfree gui` logged in once, at startup, and had no way to do
    it again -- after a daemon restart or an expired token, every connect
    failed with "not logged in" until the whole tray was restarted. Now the
    tray re-reads the stored credentials (the same ~/.catchfree.json /
    CATCHFREE_* startup used, read afresh so the password is never kept) and
    logs in ONCE per lost session. Never more: a refused login is reported,
    not retried, because a loop of failed logins is how an account gets
    locked.
    """

    def _tray(self, backend=None, credentials=lambda: STORED, **kwargs):
        backend = backend if backend is not None else ExpiringBackend()
        self.notified = []
        tray = self.build(backend, credentials=credentials, **kwargs)
        tray._notify = lambda error: self.notified.append(error)
        tray.request_snapshot()
        self.settle(tray)
        return tray

    def _lose_session(self, tray, polls=3):
        self.backend.expire()
        for _ in range(polls):
            tray.request_snapshot()
            self.settle(tray, rounds=3)

    def test_a_lost_session_is_logged_in_again_from_the_stored_credentials(self):
        tray = self._tray()
        self._lose_session(tray)
        self.assertEqual(len(self.backend.logins), 2)       # startup, then this
        self.assertEqual(self.backend.logins[-1],
                         ("test-account", "test-user", "stored-password", None, False))
        self.assertTrue(tray._snapshot["loggedIn"])
        self.assertEqual(self.notified, [])

    def test_a_refused_login_is_reported_once_and_never_retried(self):
        tray = self._tray()
        self.backend.refuse = Fault(1050, "InvalidCredentials", "Wrong password.", "", "")
        self._lose_session(tray, polls=5)
        self.assertEqual(len(self.backend.logins), 2)
        self.assertFalse(tray._snapshot["loggedIn"])
        self.assertEqual(len(self.notified), 1)
        self.assertIn("Wrong password.", self.notified[0]["message"])

    def test_the_password_never_reaches_the_notification(self):
        tray = self._tray()
        self.backend.refuse = Fault(None, "Unknown", "refused stored-password", "", "")
        self._lose_session(tray)
        self.assertNotIn("stored-password", repr(self.notified))

    def test_each_lost_session_gets_its_own_one_attempt(self):
        tray = self._tray()
        self._lose_session(tray)
        self._lose_session(tray)
        self.assertEqual(len(self.backend.logins), 3)
        self.assertTrue(tray._snapshot["loggedIn"])

    def test_a_two_step_demand_is_handed_to_a_person_and_no_sms_is_sent(self):
        tray = self._tray()
        self.backend.two_step = True
        self._lose_session(tray)
        self.assertEqual(len(self.backend.logins), 2)
        self.assertFalse(self.backend.logins[-1][4], "never send an SMS unasked")
        self.assertEqual(len(self.notified), 1)
        self.assertIn("two-step", self.notified[0]["message"])

    def test_no_stored_credentials_says_so_and_logs_nothing_in(self):
        tray = self._tray(credentials=lambda: (None, None, None))
        self._lose_session(tray)
        self.assertEqual(len(self.backend.logins), 1)       # startup only
        self.assertEqual(len(self.notified), 1)
        self.assertIn("Open catchfree", self.notified[0]["hint"])

    def test_a_tray_that_never_logged_in_does_not_start_trying_now(self):
        # A refused startup login has already cost one failed attempt; the
        # session was never there to lose, so nothing here may add another.
        backend = ExpiringBackend()
        backend.refuse = Fault(1050, "InvalidCredentials", "Wrong password.", "", "")
        tray = self._tray(backend)
        for _ in range(3):
            tray.request_snapshot()
            self.settle(tray, rounds=3)
        self.assertEqual(len(backend.logins), 1)
        self.assertEqual(self.notified, [])


class DisconnectNoteTests(TrayTestCase):
    """CLAUDE.md's one write (Device.addLogLine), offered after a successful
    disconnect. Both places a disconnect can be started -- the tray menu's own
    Disconnect action, and the fleet window's Disconnect button -- fall
    through to the same Tray.disconnect_device(), so both are exercised here
    rather than only one standing in for the other.
    """

    def _connect_and_disconnect(self, tray, trigger):
        self.backend.connect("LINE-3")
        tray.request_snapshot()
        self.settle(tray)
        status = self.backend.status()
        device_id = status["device"]["id"]
        device_name = status["device"]["name"]
        trigger()
        self.settle(tray, rounds=3)
        return device_id, device_name

    def test_disconnecting_from_the_tray_menu_prompts_for_a_note(self):
        tray = self.build()
        device_id, device_name = self._connect_and_disconnect(
            tray, tray._disconnect_action.trigger)
        self.assertIsNotNone(tray._note_dialog)
        self.assertEqual(tray._note_device_id, device_id)
        self.assertIn(device_name, tray._note_dialog._device_name)

    def test_disconnecting_from_the_fleet_window_prompts_for_a_note(self):
        tray = self.build(with_window=True)
        device_id, _name = self._connect_and_disconnect(
            tray, self.window._disconnect_button.click)
        self.assertIsNotNone(tray._note_dialog)
        self.assertEqual(tray._note_device_id, device_id)

    def test_skip_writes_nothing(self):
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        with mock.patch.object(self.backend, "add_device_log",
                               wraps=self.backend.add_device_log) as spy:
            dialog._message.setPlainText("swapped the fuse")
            dialog._skip_button.click()
            self.settle(tray)
        self.assertEqual(spy.call_count, 0)
        self.assertIsNone(tray._note_dialog)

    def test_escape_writes_nothing(self):
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        with mock.patch.object(self.backend, "add_device_log",
                               wraps=self.backend.add_device_log) as spy:
            dialog._message.setPlainText("swapped the fuse")
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
            self.settle(tray)
        self.assertEqual(spy.call_count, 0)
        self.assertIsNone(tray._note_dialog)

    def test_closing_the_dialog_writes_nothing(self):
        # The titlebar close button and plain .close() both route through
        # QDialog's own reject(), exactly like Escape -- see note.py.
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        with mock.patch.object(self.backend, "add_device_log",
                               wraps=self.backend.add_device_log) as spy:
            dialog._message.setPlainText("swapped the fuse")
            dialog.close()
            self.settle(tray)
        self.assertEqual(spy.call_count, 0)
        self.assertIsNone(tray._note_dialog)

    def test_whitespace_writes_nothing_and_save_stays_disabled(self):
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        dialog._message.setPlainText("   \n\t  ")
        APP.processEvents()
        self.assertFalse(dialog._save_button.isEnabled())
        with mock.patch.object(self.backend, "add_device_log",
                               wraps=self.backend.add_device_log) as spy:
            dialog._on_save()   # defence in depth, bypassing the disabled button
            self.settle(tray)
        self.assertEqual(spy.call_count, 0)

    def test_a_successful_save_writes_exactly_once_with_the_right_device_and_category(self):
        tray = self.build()
        device_id, _name = self._connect_and_disconnect(
            tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        self.assertGreater(dialog._category.count(), 1, "categories never loaded")
        dialog._message.setPlainText("swapped the PLC battery")
        index = dialog._category.findData("OPERATORLOG")
        self.assertGreaterEqual(index, 0)
        dialog._category.setCurrentIndex(index)
        with mock.patch.object(self.backend, "add_device_log",
                               wraps=self.backend.add_device_log) as spy:
            self.assertTrue(dialog._save_button.isEnabled())
            dialog._save_button.click()
            self.settle(tray, rounds=3)
        self.assertEqual(spy.call_count, 1)
        args, kwargs = spy.call_args
        self.assertEqual(args[0], device_id)
        self.assertEqual(args[1], "swapped the PLC battery")
        self.assertEqual(kwargs.get("categories"), ["OPERATORLOG"])
        self.assertIsNone(tray._note_dialog)
        written = "\n".join(self.backend.device_log(device_id)["lines"])
        self.assertIn("swapped the PLC battery", written)

    def test_a_failed_write_keeps_the_text_and_never_reads_as_a_failed_disconnect(self):
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        self.assertEqual(tray._state, "idle")
        dialog._message.setPlainText("swapped the fuse")
        with mock.patch.object(self.backend, "add_device_log",
                               side_effect=Talk2MError("could not reach Talk2M")):
            dialog._save_button.click()
            self.settle(tray, rounds=3)
        self.assertIsNotNone(tray._note_dialog, "the dialog must not close on a failed write")
        self.assertTrue(dialog._error.isVisible())
        self.assertIn("could not reach Talk2M", dialog._error.text())
        # The typed text is never discarded because a write failed.
        self.assertEqual(dialog._message.toPlainText(), "swapped the fuse")
        # And Save is ready to try again -- not retried automatically, but not
        # locked out either.
        self.assertTrue(dialog._save_button.isEnabled())
        # A failed note must never read as a failed disconnect: the tunnel is
        # already down, and the tray's own state must not move to "failed".
        self.assertEqual(tray._state, "idle")
        self.assertEqual(self.backend.status()["state"], State.IDLE)

    def test_the_prompt_appears_even_when_the_fleet_window_is_hidden(self):
        tray = self.build(with_window=True)
        self.assertFalse(self.window.isVisible())
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        self.assertIsNotNone(tray._note_dialog)
        self.assertTrue(tray._note_dialog.isVisible())
        self.assertFalse(self.window.isVisible(),
                         "the note prompt must not force the fleet window open")

    def test_starting_a_new_connect_discards_an_open_prompt(self):
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        self.assertIsNotNone(tray._note_dialog)
        with mock.patch.object(self.backend, "add_device_log",
                               wraps=self.backend.add_device_log) as spy:
            row = next(a for a in tray._recent_actions if a.isVisible())
            row.trigger()
            self.settle(tray, rounds=3)
        self.assertEqual(spy.call_count, 0)
        self.assertIsNone(tray._note_dialog)

    def test_a_refused_disconnect_offers_no_prompt_at_all(self):
        tray = self.build()
        self.backend.connect("LINE-3")
        tray.request_snapshot()
        self.settle(tray)
        with mock.patch.object(self.backend, "disconnect",
                               side_effect=Talk2MError("busy")):
            tray.disconnect_device()
            self.settle(tray, rounds=3)
        self.assertIsNone(tray._note_dialog)

    def test_ctrl_q_still_quits_while_the_dialog_has_focus(self):
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        with mock.patch.object(APP, "quit") as quit_called:
            QTest.keySequence(dialog, QKeySequence.StandardKey.Quit)
            self.settle(tray)
        self.assertTrue(quit_called.called)

    def test_the_dialog_grabs_to_a_picture(self):
        tray = self.build()
        self._connect_and_disconnect(tray, tray._disconnect_action.trigger)
        dialog = tray._note_dialog
        dialog.resize(420, 320)
        APP.processEvents()
        pixmap = dialog.grab()
        self.assertFalse(pixmap.isNull())
        directory = tempfile.mkdtemp(prefix="catchfree-note-shot-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "note.png")
        self.assertTrue(pixmap.save(path))
        self.assertGreater(os.path.getsize(path), 500)

"""The system tray icon: state at a glance, and the few actions worth a panel.

Imports PyQt6 at module scope, because a QObject subclass cannot be declared
without it. Nothing imports this module directly -- `qt.front_end()` does,
after `qt.load()` has already proved the binding is there -- so a box with no
Qt never reaches this file at all. See `desktop/__init__.py` for the layering.

THE TWO THREADS THIS FILE EXISTS TO KEEP APART

Qt widgets may only be touched from the thread that owns them. Touching a
QSystemTrayIcon or a QMenu from another thread is undefined behaviour of the
worst kind: it appears to work, for weeks, and then crashes once.

Two things in this front end run off the GUI thread, and each crosses back the
same way -- a pyqtSignal on a QObject that lives in the GUI thread, connected
with Qt.ConnectionType.QueuedConnection, so the slot is invoked by the GUI
thread's own event loop and the emitting thread returns immediately:

  * `EventRelay` carries Bridge's events. Bridge delivers them on its own pump
    thread (bridge.py's _drain), which ultimately feeds from the thread
    draining openvpn's stdout -- so the callback must never block, for exactly
    the reason bridge.py's own docstring gives. A queued emit copies the
    argument and posts it; it does not wait for the GUI thread to be free, and
    it does not care whether the GUI thread is blocked, busy, or has not
    started its event loop yet.

  * `Worker` carries everything in the other direction. Every Bridge call the
    tray makes -- snapshot, connect, disconnect, starting the web UI -- is an
    RPC to a root daemon over a Unix socket, and the daemon serves one request
    per connection at a time: a snapshot() issued while a connect is running
    gets no answer until that connect finishes, which is tens of seconds. Run
    on the GUI thread that is a frozen panel. So the GUI thread only ever
    submits work, and results come back through the same queued-signal
    mechanism.

Neither slot may raise. PyQt prints an unhandled exception from a slot and, in
some builds, aborts -- so `_guard` wraps the two of them and degrades to a
warning on stderr, the same choice bridge.py's _diagnostic makes for the same
reason.
"""

import os
import queue
import signal
import subprocess
import sys
import threading
import webbrowser

from PyQt6.QtCore import QObject, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QGuiApplication
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from ..bridge import Bridge
from ..web import urlfile
from . import fleet as fleet_module
from . import icon as icon_module
from . import menu as menu_module
from . import note as note_module
from . import qt as qt_module
from . import window as window_module

# How often the tray asks the daemon what is going on. Two cadences: the menu
# is shut almost all of the time, and a shut menu only needs the icon to be
# right, which changes on the order of minutes. An open menu -- or an open
# fleet window -- is being read right now, and its uptime, throughput and
# statistics lines are worth a second.
POLL_CLOSED_MS = 5000
POLL_OPEN_MS = 1000

# How long shutdown waits for the worker thread to finish whatever call it is
# inside. Bounded, and short: that call may be a 90-second daemon RPC (see
# ServiceBackend's own timeout), and Quit must not sit there. The thread is a
# daemon thread, so giving up here just means the interpreter will not wait
# for it either.
WORKER_JOIN_TIMEOUT = 2.0

# How long `Open catchfree` waits for a backgrounded `catchfree web` it
# started to come up. That command blocks until the child has bound its
# socket AND finished its Talk2M login, so this has to cover a real login,
# not just a fork.
WEB_START_TIMEOUT = 120.0

# How many devices this front end remembers connecting to. Persisted now, in
# bridge.SETTINGS_DEFAULTS' "recentDevices" -- see fleet.recent_ids for the
# encoding and that key's own comment for why it is a string. menu.py used to
# carry a paragraph explaining that there was nowhere to put this; there is.
RECENT_MEMORY = fleet_module.RECENT_MEMORY

# The worker tag a device-log fetch carries, with the device id appended.
#
# Worker.done hands every listener (tag, result) and nothing else, and the id
# has to survive the round trip: a refusal comes back as an error envelope with
# no deviceId in it, so the answer alone cannot say which site it was for. That
# matters because the selection moves while a fetch is in flight -- see
# window.py's _sync_device_log and logpane's apply_device_log, which is where
# the comparison actually happens. A prefix rather than a second signal because
# there is ONE tag namespace on Worker.done, deliberately (window.py's header
# says why), and a self-describing tag keeps it that way.
DEVICE_LOG_TAG = "device-log:"

# What the tray says when a session it had is gone and it cannot simply log
# in again. "Open catchfree" is the menu item that reaches the web UI, which
# has a real login form -- the one place a person can type a two-step code.
RELOGIN_HINT = "Open catchfree to log in."

_STOP = object()


def _warn(where, exc):
    """A bug in a slot or a worker, on stderr rather than swallowed.

    Mirrors bridge.py's _diagnostic, including using str(exc) rather than
    repr(): the same redaction rules apply to anything this process prints,
    and repr() escapes text in a way that defeats a literal replace. Nothing
    secret should reach here -- the tray's one password, the stored one it
    logs in again with (see Tray._relogin_blocking), never leaves the call
    that read it -- but the habit is the point.
    """
    print("warning: tray: %s: %s: %s" % (where, type(exc).__name__, exc),
          file=sys.stderr)


def _guard(where, call, *args):
    """Run `call`, never raise. For anything Qt or a worker thread invokes."""
    try:
        return call(*args)
    except Exception as exc:                      # noqa: BLE001 - deliberate
        _warn(where, exc)
        return None


def _amp(text):
    """Escape & so a device called "R&D line" does not grow a mnemonic.

    Qt reads & in an action's text as "underline the next character and make
    it a keyboard accelerator". Device names come from Talk2M and are not
    written with that in mind.
    """
    return (text or "").replace("&", "&&")


class EventRelay(QObject):
    """One event, from Bridge's pump thread to the GUI thread.

    `post` is handed to Bridge as its on_event callback and is therefore
    called on the pump thread. All it does is emit; with a queued connection
    that copies the reference, posts a QMetaCallEvent to the receiver's thread
    and returns, so the pump thread is never held up by whatever the GUI is
    doing -- which is the whole contract bridge.py's bounded queue exists to
    protect.

    Typed `object` rather than `dict` so PyQt hands the very dict Bridge built
    across, unconverted.
    """

    event = pyqtSignal(object)

    def post(self, payload):
        """CALLED ON THE PUMP THREAD. Must not block, must not touch a widget."""
        self.event.emit(payload)


class Worker(QObject):
    """Every Bridge call the tray makes, off the GUI thread.

    One thread and one queue, so calls are serialised. That costs nothing:
    the daemon serves one request per connection at a time anyway, so two
    threads would only queue at the socket instead of here -- and one thread
    means a Disconnect can never overtake the connect it is meant to follow.

    `done` carries (tag, result), where result is whatever the callable
    returned, or the exception it raised. A worker that let an exception
    escape would take the thread with it and silently stop answering, which
    is the failure mode bridge.py's own pump goes out of its way to avoid.
    """

    done = pyqtSignal(str, object)

    def __init__(self, parent=None):
        QObject.__init__(self, parent)
        self._queue = queue.Queue()
        self._idle = threading.Event()
        self._idle.set()
        self._thread = threading.Thread(target=self._run,
                                        name="catchfree-tray-worker", daemon=True)
        self._thread.start()

    def submit(self, tag, call):
        """Queue `call` for the worker thread. Returns immediately."""
        self._idle.clear()
        self._queue.put((tag, call))

    def _run(self):
        while True:
            item = self._queue.get()
            if item is _STOP:
                self._idle.set()
                return
            tag, call = item
            try:
                result = call()
            except Exception as exc:              # noqa: BLE001 - deliberate
                result = exc
            # Emitted BEFORE the idle flag is set, and the order is load
            # bearing: emit() posts the event to the GUI thread's queue
            # synchronously, so a test that wakes on wait_idle() and then
            # pumps the loop is guaranteed to find it already there. Setting
            # the flag first would leave a window in which the result exists
            # but has not been posted yet.
            self.done.emit(tag, result)
            if self._queue.empty():
                self._idle.set()

    def wait_idle(self, timeout=5.0):
        """Block until the queue is empty and nothing is running. For tests.

        The same role ServiceBackend.wait_for_events plays: a deterministic
        way to drive an inherently asynchronous object from a test without
        sleeping on wall time. Nothing in the running front end calls it.
        """
        return self._idle.wait(timeout)

    def stop(self):
        """Ask the worker to finish and wait, briefly. Idempotent."""
        self._queue.put(_STOP)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(WORKER_JOIN_TIMEOUT)


class Tray(QObject):
    """The icon, its menu, and the state both are drawn from.

    Everything below runs on the GUI thread. The two entry points that do not
    -- EventRelay.post and the callables handed to Worker.submit -- are marked
    where they appear.

    State is deliberately small and all of it is a cache of something else:

      _snapshot   the last Bridge.snapshot() the worker brought back
      _last_fail  the last "fail" event since the current attempt began, which
                  is what turns idle into "failed" (bridge.py has no such
                  state; app.js derives it the same way, from the same events)
      _pending    a connect has been submitted and nothing has come back yet
      _recent     device ids this front end has connected to, most recent first
      _note_dialog   the open disconnect-note dialog, or None -- see
                     _open_note_prompt and note.py's own header
      _had_session   the last snapshot said logged in -- what makes a
                     logged-out one a LOST session rather than a never-had one
      _relogin_spent this lost session has had its one re-login attempt

    THE FLEET WINDOW SHARES ALL OF IT. `window.py` holds no Bridge, no worker
    and no session; it renders what `apply_snapshot`/`apply_event` hand it and
    emits an intent when someone clicks something. This object is the single
    owner -- one Bridge, one daemon socket, one poller, one tag namespace on
    `Worker.done`, and one place that derives "failed" from the event stream.
    See window.py's own header for why that was chosen over letting the window
    subscribe to the same worker itself.
    """

    def __init__(self, bridge, relay, worker, parent=None,
                 opener=None, launcher=None, web_argv=(), recent=(),
                 credentials=None):
        QObject.__init__(self, parent)
        self._bridge = bridge
        # -> (account, user, password), read afresh from ~/.catchfree.json /
        # CATCHFREE_* each time it is called, or None for "nothing to log in
        # again with". A callable rather than the values so that the password
        # is never kept on this object: it exists only inside the one worker
        # call that logs in with it (see _relogin_blocking).
        self._credentials = credentials
        self._had_session = False
        self._relogin_spent = False
        self._relay = relay
        self._worker = worker
        # Injected so the tests never open a browser or spawn a process, and
        # so the two very different things "Open catchfree" does -- find or
        # start a server, then point a browser at it -- stay separable.
        self._opener = opener or webbrowser.open
        self._launcher = launcher or (lambda: _launch_web_daemon(web_argv))

        self._snapshot = None
        self._last_fail = None
        # The device a click has asked for, until something comes back: the
        # name for the headline, and its truth for tray_state. None means
        # nothing is pending.
        self._pending = None
        # Seeded from the settings file by build(), so the menu offers the
        # sites this person actually uses on the very first launch of the day
        # rather than after the first connect of it.
        self._recent = fleet_module.recent_ids(",".join(str(r) for r in recent or ()))
        self._snapshot_in_flight = False
        self._state = menu_module.IDLE
        self._dark = None
        self._closed = False
        self._steps = bridge.steps()
        # The fleet window, once build() has made one. None in a test that
        # drives a bare Tray, and None is a supported state throughout: every
        # use below is guarded, and a tray with no window falls back to opening
        # the browser exactly as it did before the window existed.
        self._window = None
        self._window_visible = False
        self._menu_open = False

        # The disconnect note (CLAUDE.md's one write, addLogLine). See
        # _open_note_prompt/_note_save/_note_skip/_apply_note_result.
        # _disconnect_device is captured out of the status BEFORE a
        # disconnect() is even submitted (see disconnect_device) -- a moment
        # later the session is idle and there is nothing left to name, the
        # same reason cli.py's cmd_disconnect captures it first. _note_dialog
        # is the one open prompt, if any; _note_device_id is which device it
        # belongs to; _note_categories is the account's own list
        # (Bridge.log_categories()), asked for once and cached, never
        # invented; _note_saving_dialog is set only while a write submitted
        # by that dialog is in flight, so a reply that lands after the dialog
        # was skipped or superseded has something to check itself against
        # (mirrors app.js's saveNote() comparing ui.notePrompt against its own
        # local `prompt`).
        self._disconnect_device = None
        self._note_dialog = None
        self._note_device_id = None
        self._note_categories = None
        self._note_saving_dialog = None

        self._tray = QSystemTrayIcon(self)
        self._menu = QMenu()
        self._build_menu()
        self._tray.setContextMenu(self._menu)
        # Left click does what the panel's own icons do: opens the thing.
        # Without this the icon answers only a right click, which reads as a
        # dead icon -- a left click is what anyone tries first.
        #
        # Trigger is the left click; Qt delivers Context for the right one and
        # raises the menu itself, so this must NOT fire for that or the menu
        # and a browser would both open. MiddleClick is deliberately left
        # alone: on a panel it is "close" as often as it is anything else.
        #
        # It raises the FLEET WINDOW now, not the browser. `Open catchfree` in
        # the menu still opens the browser -- two different things, and both
        # worth having: the window is the application, and the browser UI is
        # the one that works over SSH and on a phone.
        self._tray.activated.connect(
            lambda reason: _guard("activate", self._on_activated, reason))

        self._timer = QTimer(self)
        self._timer.setInterval(POLL_CLOSED_MS)
        self._timer.timeout.connect(lambda: _guard("poll", self._tick))

        # THE THREAD CROSSING. Both are QueuedConnection explicitly rather
        # than AutoConnection: Auto would give the same behaviour today
        # (sender and receiver are in different threads, so Qt picks queued),
        # but it decides that per emit, at run time, from thread affinity --
        # and the one thing this connection must never do is silently become
        # direct because something moved. Named here, it cannot.
        self._relay.event.connect(self._on_event, Qt.ConnectionType.QueuedConnection)
        self._worker.done.connect(self._on_worker_done, Qt.ConnectionType.QueuedConnection)

        self._menu.aboutToShow.connect(lambda: _guard("menu-open", self._menu_opened))
        self._menu.aboutToHide.connect(lambda: _guard("menu-close", self._menu_closed))

        hints = QGuiApplication.styleHints()
        changed = getattr(hints, "colorSchemeChanged", None)
        if changed is not None:
            # Plasma can switch between its light and dark schemes while this
            # process runs, and an icon painted for the other one is the one
            # thing on the panel that would then be illegible.
            changed.connect(lambda *_a: _guard("scheme", self._repaint))

        self._repaint()
        self._refresh_menu()

    # -- lifecycle

    def attach_window(self, window):
        """Adopt a FleetWindow as this tray's view. Wires it both ways.

        Separate from __init__ so a Tray can still be built without one -- the
        tests that predate the window drive a bare tray, and nothing about the
        panel needs a window to exist.

        Every signal below is an INTENT, not a call into the Bridge: the window
        never touches it. The connections are ordinary direct ones because both
        objects live in the GUI thread and always will; the two queued
        connections in this file are the ones that genuinely cross a thread,
        and naming these queued too would only blur which is which.
        """
        self._window = window
        self._window_action.setVisible(True)
        window.connect_requested.connect(
            lambda device_id, name: _guard("window-connect", self.connect_device,
                                           device_id, name))
        window.device_log_requested.connect(
            lambda device_id: _guard("window-device-log",
                                     self.request_device_log, device_id))
        window.disconnect_requested.connect(
            lambda: _guard("window-disconnect", self.disconnect_device))
        window.browser_requested.connect(lambda: _guard("window-open", self._open_web))
        # The device's own web page, not this client's -- so it goes straight
        # to the opener and never through _open_web, which would find or
        # start a catchfree web server first. The URL was already validated
        # by fleet.gateway_url before any of it became a link.
        window.device_page_requested.connect(
            lambda url: _guard("window-device-page", self._opener, url))
        window.quit_requested.connect(lambda: _guard("window-quit", self.quit))
        window.visibility_changed.connect(
            lambda visible: _guard("window-visible", self._window_shown, visible))
        window.update_state(self._snapshot, self._last_fail, self._pending)
        # The session log's backlog, once. Bridge.logs() replays what this
        # client has already done -- the login, and the connect that is
        # currently up -- into a window that was built long after any of it
        # happened. Live events reach the same buffer through EventRelay from
        # here on, so this is asked for exactly once and never polled.
        self._worker.submit("logs", self._bridge.logs)

    def show(self, with_icon=True):
        """Start polling, and put the icon on the panel if there is one.

        `with_icon` False is MODE 3 -- Qt runs, this session has no system tray.
        Everything else about this object still works and is still needed: it
        is what holds the Bridge, polls the daemon and feeds the window. Only
        the icon is skipped.
        """
        if with_icon:
            self._tray.show()
        self._timer.start()
        self.request_snapshot()

    def show_window(self):
        """Raise the fleet window. -> False when there is none to raise."""
        if self._window is None:
            return False
        self._window.raise_window()
        return True

    def shutdown(self):
        """Stop everything this object started. NEVER touches the tunnel.

        Called from quit() and from run()'s finally, so it must be idempotent
        and must not raise: by the time it runs there may be nobody left to
        show an error to.

        What it does NOT do is the important half. There is no disconnect()
        here and there never may be. The tunnel belongs to catchfreed, which
        outlives this process exactly the way it outlives a terminal; a tray
        icon that dropped a colleague's tunnel because someone tidied their
        panel would be a far worse bug than any crash. bridge.close() ->
        backend.release() -> ServiceBackend.close() closes this client's
        socket and nothing else -- release() is explicitly not logout(), see
        service.py.
        """
        if self._closed:
            return
        self._closed = True
        # Before the window and the worker: a note dialog left on screen past
        # shutdown would be a stray top-level widget with nothing left running
        # behind it, and closing it this way writes nothing (see
        # _discard_note_prompt) -- Quit must not turn an unfinished note into
        # a write nobody asked for.
        _guard("shutdown.note", self._discard_note_prompt)
        _guard("shutdown.timer", self._timer.stop)
        _guard("shutdown.tray", self._tray.hide)
        if self._window is not None:
            # hide(), not close(): close() runs closeEvent, which in mode 3
            # emits quit_requested and would re-enter this object's quit()
            # while it is halfway through shutting down.
            _guard("shutdown.window", self._window.hide)
        _guard("shutdown.worker", self._worker.stop)
        _guard("shutdown.bridge", self._bridge.close)

    def quit(self):
        """The Quit action. Stops the tray; leaves the tunnel exactly as it is."""
        self.shutdown()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # -- the menu skeleton
    #
    # Built once and then only ever updated: texts, visibility and the device
    # id behind each recent entry. A QMenu that is rebuilt while it is open --
    # and this one refreshes at 1 Hz precisely while it is open -- flickers,
    # loses the highlighted row under the pointer, and on some styles closes
    # itself.

    def _build_menu(self):
        self._title = self._menu.addAction("catchfree")
        self._title.setEnabled(False)
        self._detail = self._menu.addAction("")
        self._detail.setEnabled(False)
        self._menu.addSeparator()

        self._disconnect_action = self._menu.addAction("Disconnect")
        self._disconnect_action.triggered.connect(
            lambda: _guard("disconnect", self.disconnect_device))

        self._recent_header = self._menu.addSection("Connect to")
        self._recent_actions = []
        for _ in range(menu_module.RECENT_LIMIT):
            action = QAction("", self._menu)
            # The action is captured as a default argument rather than read
            # back out of sender(): these slots are plain Python callables,
            # not methods of a QObject receiver, so sender() is not this Tray
            # and would answer None. The leading argument is `triggered`'s own
            # checked flag, which nothing here wants.
            action.triggered.connect(
                lambda _checked=False, a=action: _guard("connect", self._connect_from, a))
            self._menu.addAction(action)
            self._recent_actions.append(action)

        self._menu.addSeparator()
        # The window, and the browser, as two separate entries -- they are two
        # different things. This one is hidden until a window exists, rather
        # than shown-and-dead, so a tray built without one (a test) has no
        # action that does nothing.
        self._window_action = self._menu.addAction("Fleet window")
        self._window_action.triggered.connect(
            lambda: _guard("window", self.show_window))
        open_action = self._menu.addAction("Open catchfree")
        open_action.triggered.connect(lambda: _guard("open", self._open_web))
        quit_action = self._menu.addAction("Quit")
        quit_action.triggered.connect(lambda: _guard("quit", self.quit))
        self._window_action.setVisible(False)

    # -- rendering, all of it on the GUI thread

    def _repaint(self):
        """Redraw the icon for the current state and colour scheme."""
        app = QApplication.instance()
        self._dark = icon_module.is_dark(app) if app is not None else False
        self._tray.setIcon(icon_module.icon(self._state, self._dark))

    def _refresh_menu(self):
        """One pass from state to pixels. Cheap: no RPC, no allocation to speak of."""
        state = menu_module.tray_state(self._snapshot, self._last_fail, self._pending)
        if state != self._state:
            self._state = state
            self._repaint()

        title, detail = menu_module.headline(self._snapshot, state, self._last_fail,
                                             pending_name=self._pending)
        self._title.setText(_amp(title))
        self._detail.setText(_amp(detail))
        self._detail.setVisible(bool(detail))
        # The panel tooltip says the same thing without opening anything,
        # which for a tray icon is most of the value.
        self._tray.setToolTip("catchfree - %s%s" % (title, "\n" + detail if detail else ""))

        self._disconnect_action.setVisible(menu_module.can_disconnect(self._snapshot))

        connected = ((self._snapshot or {}).get("status") or {}).get("device") or {}
        rows = menu_module.recent_devices((self._snapshot or {}).get("fleet") or [],
                                          self._recent, exclude=connected.get("id"))
        for action, row in zip(self._recent_actions, rows):
            name = row.get("name") or str(row.get("id"))
            action.setText(_amp(name))
            # The id AND the unescaped name, because the text on the action has
            # been through _amp() and un-escaping it again would be one more
            # thing to get wrong for a device actually called "A && B".
            action.setData((row.get("id"), name))
            action.setVisible(True)
        for action in self._recent_actions[len(rows):]:
            action.setVisible(False)
            action.setData(None)
        self._recent_header.setVisible(bool(rows))

        if self._window is not None:
            # The window draws its headline, checklist, statistics and table
            # from exactly the three pieces of state this menu just used. Handed
            # over rather than re-derived, so the panel and the window cannot
            # say different things in the same second -- which is the whole
            # reason there is one owner (see attach_window, and window.py's
            # own header).
            self._window.update_state(self._snapshot, self._last_fail, self._pending)

    # -- polling

    def request_snapshot(self):
        """Ask the worker for a fresh snapshot, unless one is already in flight.

        The guard matters more than it looks: a snapshot issued while the
        daemon is inside a connect does not answer until that connect ends, so
        without it a 1 Hz timer would queue thirty of them behind one slow
        call and then apply them all at once.
        """
        if self._closed or self._snapshot_in_flight:
            return
        self._snapshot_in_flight = True
        self._worker.submit("snapshot", self._bridge.snapshot)

    def request_device_log(self, device_id):
        """Ask the daemon for one device's Talk2M logbook. Read-only, like
        everything else here except the disconnect note.

        NOT guarded against a second one being in flight, unlike
        request_snapshot: the window has already decided this is worth asking
        (see its LOG_FETCH_DEBOUNCE_MS), and refusing a second fetch here would
        mean a person who moved on to another site got the first site's log or
        nothing at all. Two are serialised by the worker's single thread and
        the later answer is the one that matches the selection; the earlier one
        is dropped on arrival rather than drawn.
        """
        if self._closed:
            return
        self._worker.submit(DEVICE_LOG_TAG + str(device_id),
                            lambda: self._bridge.device_log(device_id))

    def _tick(self):
        # Uptime is recomputed from `since` on every tick with no round trip
        # (see menu.uptime_text), so an open menu counts up smoothly even
        # while a snapshot is still in flight.
        self._refresh_menu()
        self.request_snapshot()

    def _menu_opened(self):
        self._menu_open = True
        self._retime()
        self._refresh_menu()
        self.request_snapshot()

    def _menu_closed(self):
        self._menu_open = False
        self._retime()

    def _window_shown(self, visible):
        """The fleet window appeared or went away.

        A visible window is being read right now, and its uptime and live
        statistics are worth a second -- the same reasoning as an open menu,
        and the same cadence. A hidden one is worth nothing, so the poll drops
        straight back to the idle rate rather than keeping a daemon RPC per
        second running for a window nobody can see.
        """
        self._window_visible = bool(visible)
        self._retime()
        if visible:
            self._refresh_menu()
            self.request_snapshot()

    def _retime(self):
        """Pick the poll interval from whether anything is actually being read."""
        fast = self._menu_open or self._window_visible
        self._timer.setInterval(POLL_OPEN_MS if fast else POLL_CLOSED_MS)

    # -- actions

    def _connect_from(self, action):
        data = action.data() if action is not None else None
        if not data:
            return                      # a hidden slot in the pool; nothing behind it
        device_id, name = data
        self.connect_device(device_id, name)

    def connect_device(self, device_id, name=None):
        self._remember(device_id)
        self._pending = name or str(device_id)
        self._last_fail = None
        # Starting a new attempt is "navigating away" from whatever the last
        # disconnect offered a note for -- see app.js's requestConnect() for
        # the same rule. Discarded, not saved: identical to Skip.
        self._discard_note_prompt()
        if self._window is not None:
            self._window.set_error(None)
        self._refresh_menu()
        self._worker.submit("connect", lambda: self._bridge.connect(device_id))

    def disconnect_device(self):
        # Captured BEFORE the teardown, exactly like cli.py's cmd_disconnect:
        # once disconnect() returns (on the worker thread, asynchronously) the
        # session is idle and status.device is gone, so this is the only
        # moment left that still knows which device a note would belong to.
        # Read from the last snapshot this tray actually has -- the same
        # status the Disconnect action itself was offered from, since it is
        # only ever visible/enabled while connected.
        status = (self._snapshot or {}).get("status") or {}
        device = status.get("device")
        self._disconnect_device = dict(device) if device else None
        self._worker.submit("disconnect", self._bridge.disconnect)

    def _remember(self, device_id):
        """Move a device to the front of the recent list, and save it.

        Saved through the worker like every other Bridge call, even though
        set_settings touches only a local file and never the daemon: the rule
        in this file is that the GUI thread submits and never calls, and one
        exception to it is how the rule stops being true. A settings write
        queued behind a running connect is harmless -- the ids are already in
        memory, and the file only has to be right by the time this process
        exits.
        """
        key = str(device_id)
        self._recent = [key] + [d for d in self._recent if d != key]
        del self._recent[RECENT_MEMORY:]
        setting = fleet_module.recent_setting(self._recent)
        self._worker.submit(
            "settings", lambda: self._bridge.set_settings({"recentDevices": setting}))

    def _on_activated(self, reason):
        """A click on the icon itself. Only the left one does anything.

        Qt reports the right click as Context and pops the context menu on
        its own, so acting on anything but Trigger here would raise a window
        at the same moment the menu appeared.

        The left click raises the fleet window, which is what every other icon
        on a Plasma panel does with its own application. The browser UI stays
        on the menu's `Open catchfree`; a tray with no window at all (nothing
        builds one today, but a bare Tray in a test does) falls back to it.
        """
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            if not self.show_window():
                self._open_web()

    def _open_web(self):
        """Open the browser UI, backgrounding a `catchfree web` if there is none.

        Submitted to the worker, not run here: finding a server is a file
        read, but starting one blocks for a whole Talk2M login.
        """
        self._worker.submit("open", self._open_web_blocking)

    def _open_web_blocking(self):
        """CALLED ON THE WORKER THREAD. Touches no widget.

        urlfile.find_running() is the one mechanism for "is a `catchfree web`
        up", shared with `web --open`/`--stop`; a second way to answer that
        question would be a second way to get it wrong.
        """
        record = urlfile.find_running()
        if record is None:
            self._launcher()
            record = urlfile.find_running()
        if record is None:
            return "could not start the web UI"
        self._opener(urlfile.url(record))
        return None

    # -- the two slots that run on the GUI thread but are fed from elsewhere

    def _on_event(self, payload):
        """A Bridge event, ON THE GUI THREAD, via EventRelay's queued signal.

        The failure bookkeeping mirrors app.js's own catchfreeEvent: a "fail"
        is remembered so idle can render as "failed", and the first "start" of
        a fresh attempt clears it, because by then the failure is history.
        Nothing here calls the daemon -- an event arrives once per openvpn log
        line, and a snapshot() per line would be an RPC storm against a daemon
        that is, at that exact moment, too busy to answer one.

        THE FIRST "start" DOES NOT CLEAR `_pending`, and that is a fix rather
        than an omission. It used to, on the reasoning that the attempt was now
        visibly under way and the placeholder had done its job -- but the
        snapshot behind `tray_state` is STALE for the whole of a connect (the
        worker is one thread, and a snapshot() submitted while connect() is
        running does not answer until connect() finishes), so it still says
        "idle". Clearing the placeholder therefore sent the icon, the headline
        and the window's whole card back to "Not connected" one event into
        every connect, and left them there for the ten to twenty seconds that
        followed. `_pending` now means what it says -- something was asked for
        and no snapshot has confirmed the outcome yet -- and is cleared by the
        next snapshot to come back, or by a "fail" event, whichever is first.
        """
        try:
            payload = payload or {}
            if self._window is not None:
                # Buffered, not rendered: _refresh_menu below hands the window
                # everything at once, so one event costs one render rather
                # than two.
                self._window.push_event(payload)
            if payload.get("status") == "fail":
                self._last_fail = payload
                self._pending = None
            elif payload.get("status") == "start" and self._steps \
                    and payload.get("step") == self._steps[0]:
                self._last_fail = None
            self._refresh_menu()
        except Exception as exc:                  # noqa: BLE001 - deliberate
            _warn("event", exc)

    def _on_worker_done(self, tag, result):
        """A worker call's outcome, ON THE GUI THREAD, via Worker's queued signal."""
        try:
            if tag == "snapshot":
                self._snapshot_in_flight = False
                if isinstance(result, dict):
                    self._snapshot = result
                    # A snapshot is the authoritative answer, so whatever was
                    # pending is now decided one way or the other. This is the
                    # ONLY place a successful attempt's placeholder is dropped
                    # -- see _on_event for why the first event must not do it.
                    self._pending = None
                    self._watch_session(result)
                    if self._window is not None:
                        # The traffic graph's one sample, and the only place
                        # anything is ever recorded into it: a POLL, never an
                        # event. See window.push_stats, which decides whether
                        # this reading is worth keeping at all -- the tray does
                        # not, because "is anyone looking at the card" is the
                        # window's own fact.
                        self._window.push_stats(result)
            elif tag in ("connect", "disconnect"):
                ok = isinstance(result, dict) and bool(result.get("ok"))
                if not ok:
                    error = (result.get("error") if isinstance(result, dict) else None) or {}
                    self._notify(error)
                    if self._window is not None:
                        # The same refusal, in the window as well as in a
                        # desktop notification: someone looking at the fleet
                        # list should not have to catch a toast to find out why
                        # nothing happened.
                        self._window.set_error(error)
                elif self._window is not None:
                    self._window.set_error(None)
                if tag == "disconnect":
                    # Consumed here regardless of ok -- a refused disconnect
                    # leaves nothing to offer a note for either, and the value
                    # must not linger for whatever disconnect happens next.
                    device = self._disconnect_device
                    self._disconnect_device = None
                    if ok:
                        # Never for a refusal: CLAUDE.md is explicit that this
                        # write must never look automatic, and a prompt after
                        # a failure would read as exactly that. The tunnel is
                        # already down by the time this can even run, so a
                        # failure INSIDE the note (see _apply_note_result) can
                        # never be mistaken for a failed disconnect either.
                        self._open_note_prompt(device)
                # The state the daemon is in now is worth one call, whichever
                # way it went.
                self.request_snapshot()
            elif tag.startswith(DEVICE_LOG_TAG):
                # Straight through to the window, which is the only thing that
                # knows what is selected NOW and therefore the only thing that
                # can tell a stale answer from a current one. A refusal is
                # rendered inside the pane and nowhere else -- no notification,
                # no request_snapshot, nothing that touches the table, the card
                # or the tunnel: a log this account may not read is not a
                # failure of anything the person was doing.
                if self._window is not None:
                    self._window.apply_device_log(tag[len(DEVICE_LOG_TAG):], result)
            elif tag == "logs":
                if isinstance(result, dict) and result.get("ok") \
                        and self._window is not None:
                    self._window.seed_events(result.get("rows") or [])
            elif tag == "note-categories":
                if isinstance(result, dict) and result.get("ok"):
                    self._note_categories = list(result.get("categories") or [])
                    if self._note_dialog is not None:
                        self._note_dialog.set_categories(self._note_categories)
            elif tag == "note-write":
                dialog = self._note_saving_dialog
                self._note_saving_dialog = None
                # Stale unless this is still the prompt it was submitted for --
                # skipped, or superseded by a fresh connect, while the write
                # was in flight. Mirrors app.js's saveNote() comparing
                # ui.notePrompt against the `prompt` it captured locally.
                if dialog is not None and dialog is self._note_dialog:
                    self._apply_note_result(dialog, result)
            elif tag == "relogin":
                self._apply_relogin_result(result)
            elif tag == "open" and isinstance(result, str) and result:
                # A string here is the one thing _open_web_blocking returns on
                # failure; an exception falls through to the warning below.
                self._notify({"message": result})
            if isinstance(result, Exception):
                _warn(tag, result)
            self._refresh_menu()
        except Exception as exc:                  # noqa: BLE001 - deliberate
            _warn("worker-done", exc)

    # -- a session that ended under the tray

    def _watch_session(self, snapshot):
        """Log in again, once, when a session this tray had is gone.

        `catchfree gui` used to log in at startup and never again, so a daemon
        restart (a deploy, a reboot of the service), the daemon's idle reaper,
        or Talk2M expiring the token left a tray whose every connect failed
        with "not logged in" until it was restarted by hand. Bridge now reports
        the loss (see Bridge._saw); this is what answers it.

        ONE attempt per lost session, and that is the rule that matters most
        here: a refused login is reported and never retried, because a tray
        retrying a wrong stored password every five seconds is how an account
        collects a lockout. Only a TRANSITION counts -- a tray whose startup
        login was refused never had a session, has already spent its one
        failed attempt, and must not add a second now. A session that comes
        back by any route (this attempt, or the web UI's login form) resets
        both flags, so the next loss gets its own attempt.

        Not while the service itself is down: that is not a lost session but
        an unanswered question, and logging in to a daemon that is not there
        would only burn the attempt.
        """
        if snapshot.get("loggedIn"):
            self._had_session = True
            self._relogin_spent = False
            return
        if not snapshot.get("serviceOk") or not self._had_session \
                or self._relogin_spent:
            return
        self._had_session = False
        self._relogin_spent = True
        self._worker.submit("relogin", self._relogin_blocking)

    def _relogin_blocking(self):
        """Read the stored credentials and log in with them. -> a Bridge envelope.

        CALLED ON THE WORKER THREAD. The password is a local of this frame and
        of the Bridge.login it is handed to, which redacts it from anything it
        returns -- never an attribute, never in the result, never logged. Never
        sends an SMS: a code nobody asked for is not something to trigger from
        a timer, so a two-step account is handed to a person instead (see
        _apply_relogin_result).
        """
        try:
            account, user, password = self._credentials() if self._credentials else \
                (None, None, None)
        except Exception as exc:          # noqa: BLE001 - a bad file is a message
            return {"ok": False, "error": {
                "message": "The Talk2M session has ended, and the stored "
                           "credentials could not be read (%s)." % type(exc).__name__,
                "hint": RELOGIN_HINT}}
        if not (account and user and password):
            return {"ok": False, "error": {
                "message": "The Talk2M session has ended.",
                "hint": "No stored credentials to log in again with. " + RELOGIN_HINT}}
        return self._bridge.login(account, user, password)

    def _apply_relogin_result(self, result):
        """ON THE GUI THREAD. Success is quiet; anything else is said once."""
        if isinstance(result, dict) and result.get("ok"):
            if self._window is not None:
                self._window.set_error(None)
            self.request_snapshot()
            return
        if isinstance(result, dict) and result.get("twoStep") is not None:
            error = {"message": "The Talk2M session has ended, and logging in "
                                "again needs a two-step code.",
                     "hint": RELOGIN_HINT}
        elif isinstance(result, dict):
            refused = result.get("error") or {}
            error = {"message": "The Talk2M session has ended, and logging in "
                                "again was refused: %s"
                                % (refused.get("message") or "no reason given"),
                     "hint": refused.get("hint") or RELOGIN_HINT}
        else:
            return                        # an exception: _on_worker_done warns
        self._notify(error)
        if self._window is not None:
            self._window.set_error(error)

    # -- the disconnect note: CLAUDE.md's one write (Device.addLogLine)
    #
    # Every path here mirrors app.js's own openNotePrompt/noteForm/saveNote/
    # skipNote -- see note.py's module header for the settled rules. Nothing
    # below fires from a render, a poll, or a timer: the dialog only ever
    # opens from a successful disconnect (_on_worker_done, above) and the
    # write only ever happens from NoteDialog.save_requested, which only ever
    # fires from a person clicking Save with the button enabled.

    def _open_note_prompt(self, device):
        """Offer the note dialog for `device`, ON THE GUI THREAD.

        `device` is whatever disconnect_device() captured out of the status
        BEFORE the teardown. None -- nothing was captured, or the disconnect
        was a no-op the daemon reported with no device at all -- means there
        is nothing to write a note against, so nothing opens; the same rule
        cli.py's cmd_disconnect already applies to its own --note.
        """
        device_id = device.get("id") if device else None
        if device_id is None:
            return
        # A leftover from an earlier disconnect, if the daemon somehow answers
        # two in a row without anyone touching the first prompt -- discarded,
        # never carried over onto a different device's write.
        self._discard_note_prompt()
        dialog = note_module.NoteDialog(device.get("name") or "")
        self._note_dialog = dialog
        self._note_device_id = device_id
        dialog.save_requested.connect(
            lambda message, category: _guard(
                "note-save", self._note_save, dialog, message, category))
        dialog.skip_requested.connect(
            lambda: _guard("note-skip", self._note_skip, dialog))
        # Ctrl+Q must work from this dialog too -- see note.py's own comment
        # on why the window's WindowShortcut does not reach a separate
        # top-level widget.
        dialog.quit_requested.connect(lambda: _guard("note-quit", self.quit))
        if self._note_categories is not None:
            dialog.set_categories(self._note_categories)   # already known
        else:
            self._worker.submit("note-categories", self._bridge.log_categories)
        # Parentless and explicitly raised -- see note.py's class docstring
        # for why this does not try to raise the fleet window first. Works
        # the same way whether that window is open, hidden, or was never
        # built (with_window=False, as every bare-tray test here uses).
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _note_skip(self, dialog):
        """Skip, Escape, or the dialog's own close button. Writes nothing."""
        if dialog is not self._note_dialog:
            return   # already discarded by a fresh connect, or superseded
        self._note_dialog = None
        self._note_device_id = None

    def _discard_note_prompt(self):
        """Close whatever note prompt is open, writing nothing. Idempotent.

        `self._note_dialog` is cleared BEFORE close() so the reject() that
        close() triggers (see NoteDialog.reject) finds nothing left to act
        on in _note_skip -- one discard, not two.
        """
        dialog = self._note_dialog
        self._note_dialog = None
        self._note_device_id = None
        if dialog is not None:
            dialog.close()

    def _note_save(self, dialog, message, category):
        """Save clicked. The only path that calls Bridge.add_device_log."""
        if dialog is not self._note_dialog:
            return   # a stale signal from a dialog already discarded
        dialog.set_pending(True)
        dialog.set_error(None)
        device_id = self._note_device_id
        categories = [category] if category else []
        self._note_saving_dialog = dialog
        self._worker.submit(
            "note-write",
            lambda: self._bridge.add_device_log(device_id, message, categories))

    def _apply_note_result(self, dialog, result):
        """A note write's outcome, ON THE GUI THREAD. Mirrors app.js's saveNote().

        Never touches connect/disconnect state: whatever this says, the
        tunnel is already down, and nothing here calls request_snapshot() or
        _notify() -- a failed note must not read as a failed disconnect.
        """
        dialog.set_pending(False)
        if isinstance(result, dict) and result.get("ok"):
            if (result.get("result") or {}).get("written"):
                self._note_dialog = None
                self._note_device_id = None
                # accept(), not close(): close() -> reject() -> skip_requested,
                # which would misreport a successful save as a discard. accept()
                # just hides it.
                dialog.accept()
                return
            # bridge.py's own answer for a message it decided was blank after
            # all -- Save was already inert for that case client-side, but
            # reaching this means it happened anyway.
            dialog.set_error("The message was empty.")
            return
        if isinstance(result, dict):
            error = result.get("error") or {}
            dialog.set_error(error.get("message") or "Could not save the note.")
            return
        # Worker.done carries the exception itself as `result` when the
        # submitted call raised (see Worker's own docstring) -- the generic
        # `if isinstance(result, Exception): _warn(...)` below still logs it.
        dialog.set_error("Could not reach the catchfree service.")

    def _notify(self, error):
        """Show a refusal as a desktop notification. Never a dialog.

        A tray application has no window to put an error in yet, and a modal
        dialog from a panel icon is the wrong shape for "that did not work".
        """
        # str() rather than trusting the shape: this is fed from a Bridge error
        # envelope on one path and from this file's own text on another, and
        # showMessage takes a string or nothing.
        message = str((error or {}).get("message") or "that did not work")
        hint = (error or {}).get("hint")
        self._tray.showMessage("catchfree", "%s\n%s" % (message, hint) if hint else message,
                               QSystemTrayIcon.MessageIcon.Warning, 8000)


def _launch_web_daemon(argv_extra=()):
    """Background a `catchfree web`, blocking until it is serving.

    CALLED ON THE WORKER THREAD.

    No `--daemon` here: that flag is gone (see cli.py's build_parser and
    cmd_web) -- backgrounding is what `catchfree web` does with no mode flag
    at all now, and passing the old flag would be an unrecognized argument,
    which argparse answers with exit(2) and nothing started. `--no-browser`
    stays: this call wants the pid and the published URL, not a second
    browser window opened by the child itself.

    NO CREDENTIALS ARE PASSED. Not on argv -- argv is world-readable through
    ps and /proc -- and not in the environment either: the child resolves
    ~/.catchfree.json and CATCHFREE_* for itself, exactly as it would if it
    had been typed at a shell. A box set up for the CLI therefore logs the web
    UI in automatically, and one that is not lands on the web UI's own login
    screen, which is the correct outcome in both cases.

    PYTHONPATH is extended with the directory holding the `catchfree` package
    so `python3 -m catchfree` resolves however this process was started -- a
    source checkout, an installed package, or a working directory somewhere
    else entirely.
    """
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    root = os.path.dirname(package)
    env["PYTHONPATH"] = root + os.pathsep + existing if existing else root
    command = [sys.executable, "-m", "catchfree"] + list(argv_extra) + \
              ["web", "--no-browser"]
    try:
        subprocess.run(command, env=env, timeout=WEB_START_TIMEOUT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _warn("web", exc)


def build(backend, account=None, user=None, password=None, sms_code=None,
          send_sms=False, opener=None, launcher=None, web_argv=(),
          with_window=True, hide_on_close=True, credentials=None):
    """Wire a Tray, and its window, to a backend. Everything but the event loop.

    Order matters and is the reason this is a function rather than four lines
    in run(): the relay has to exist before the Bridge, because Bridge starts
    its pump thread in __init__ and only if it was given an on_event. Split
    apart from run() so a test can drive a real Tray, against a real Bridge,
    without an event loop.

    The login is attempted here, synchronously, before the icon appears --
    same shape as web/server.py's run(), and for the same reason: a box
    already set up for the CLI must not need a second, interactive setup for
    the desktop front end. The password lives in this call's stack and the one
    Bridge.startup_login makes out of it, and nowhere else.

    The recent-device list is read here too, synchronously and directly rather
    than through the worker. That is the one Bridge call this file makes off
    the worker, and it is safe for the reason the rule exists: get_settings()
    reads a local JSON file and never touches the backend, so it cannot block
    on a daemon RPC -- and there is no event loop yet to freeze if it somehow
    did. Doing it here rather than lazily is what puts the right devices in
    the menu before the icon is ever shown.

    `credentials`, when given, is how the tray logs in AGAIN after the
    session ends under it -- a callable that re-reads the same stored
    credentials, rather than this call's own password, which is not kept
    (see Tray._watch_session).

    -> (tray, window), where window is None when `with_window` is False.
    """
    relay = EventRelay()
    worker = Worker()
    bridge = Bridge(backend, on_event=relay.post,
                    default_account=account, default_user=user)
    if account and user and password:
        bridge.startup_login(account, user, password,
                             sms_code=sms_code, send_sms=send_sms)
    settings = bridge.get_settings()
    recent = fleet_module.recent_ids((settings.get("settings") or {}).get("recentDevices", ""))
    tray = Tray(bridge, relay, worker, opener=opener, launcher=launcher,
                web_argv=web_argv, recent=recent, credentials=credentials)
    window = None
    if with_window:
        window = window_module.FleetWindow(steps=bridge.steps(),
                                           hide_on_close=hide_on_close)
        tray.attach_window(window)
    return tray, window


def run(backend, account=None, user=None, password=None, sms_code=None,
        send_sms=False, verbose=False, argv=None, web_argv=(), ready=None,
        credentials=None):
    """`catchfree gui`: the tray and its window, until Quit. -> an exit code.

    Raises qt.Unavailable for the one failure mode that can still be raised at
    this point -- PyQt6 missing, or no display -- both of which qt.application()
    decides. (The third, a Qt platform plugin that will not load, exits the
    process from inside Qt's own fatal handler; see qt.py.) cli.py turns it into
    one line on stderr and a non-zero exit.

    MODE 3 IS NO LONGER FATAL. `isSystemTrayAvailable()` false means a bare
    window manager, or a Plasma session with the tray widget removed -- and now
    that there is a window, that costs the icon and nothing else. The window
    opens, one line says there is no tray, and Quit comes from the window (its
    button, or Ctrl+Q), which is what stops the process being invisible and
    unkillable from the desktop. Closing the window quits too in that mode, and
    only in that mode: with a tray, closing hides, the way a panel application
    behaves.

    `ready`, when given, is called with the built Tray right after the icon
    (or, in mode 3, the window) is shown and the signal handlers are wired --
    and before app.exec(). That is exactly where cli.py hooks in the
    fork/pipe/URL-file machinery that turns this ordinary, blocking call into
    a detached one from the outside (cmd_gui_background/_gui_child), or
    registers an attached one so `--stop`/`--open` can still find it
    (cmd_gui_foreground) -- mirroring web_server.run()'s own `ready` hook, and
    for the same reason: this function never forks, backgrounds, or decides
    what gets published. It only guarantees that by the time `ready` runs, a
    signal sent to this process's pid already reaches a live handler (see
    _wire_signals), so a caller cannot publish a pid and lose a race with the
    handler that is supposed to answer it.
    """
    app = qt_module.application(argv=argv, verbose=verbose)
    have_tray = qt_module.tray_available()
    if not have_tray:
        print("catchfree: this session has no system tray; opening the window "
              "only.", file=sys.stderr)
    tray, window = build(backend, account=account, user=user, password=password,
                         sms_code=sms_code, send_sms=send_sms, web_argv=web_argv,
                         hide_on_close=have_tray, credentials=credentials)
    tray.show(with_icon=have_tray)
    if not have_tray and window is not None:
        window.show()
    heartbeat = _wire_signals(tray)
    if ready is not None:
        ready(tray)
    try:
        return app.exec()
    finally:
        heartbeat.stop()
        tray.shutdown()


def _wire_signals(tray):
    """Make Ctrl-C, SIGTERM and SIGUSR1 do what the menu's own actions do.
    -> the timer that makes any of them actually run.

    Two halves, and both are needed. `app.exec()` is a C++ loop that does not
    return to the interpreter, so a Python signal handler installed here would
    not actually run until some other Qt event happened to cross back into
    Python -- which, for a tray sitting idle with its menu shut, could be
    minutes. A timer that does nothing five times a second gives the
    interpreter that chance, which is what turns each handler from theory
    into something that actually fires.

    Three signals, one mechanism, and the same split `catchfree web` uses:
    SIGINT (Ctrl-C, in the terminal that started an attached gui) and SIGTERM
    (`catchfree gui --stop`, from any terminal, attached or not -- see
    cmd_gui_stop) both quit; SIGUSR1 (`catchfree gui --open`, likewise from
    any terminal) raises the window instead -- the one thing a second process
    can legitimately ask this one to do to its own window, and the only
    reason it can: this handler runs INSIDE the process that owns the
    window, so calling show_window() here is exactly what a left click on
    the icon already does, not a foreign process reaching in. See
    cmd_gui_open's own docstring for why no other mechanism was on the
    table, and for the honest limit on what raising accomplishes under a
    strict Wayland compositor.

    Quitting goes through Tray.quit() like the menu item does, so it obeys
    the same rule: the tunnel is not touched. That is also why an unclean
    death here would be survivable -- catchfreed holds the tunnel -- but a
    clean one still releases the socket and stops the pump.

    signal.signal is only legal on the main thread; a caller running run() on
    another one gets the timer and no handlers rather than an exception.
    SIGUSR1 does not exist on Windows, hence the hasattr guard -- an attached
    gui there still gets Ctrl-C, it just cannot be raised or stopped from
    another terminal (which, on a platform with no os.fork() either, has no
    backgrounded gui to find in the first place; see cmd_gui_background).
    """
    heartbeat = QTimer(tray)
    heartbeat.timeout.connect(lambda: None)
    heartbeat.start(200)
    try:
        signal.signal(signal.SIGINT, lambda *_args: tray.quit())
        signal.signal(signal.SIGTERM, lambda *_args: tray.quit())
        if hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1,
                          lambda *_args: _guard("raise", tray.show_window))
    except ValueError:
        pass
    return heartbeat

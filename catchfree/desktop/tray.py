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
from . import icon as icon_module
from . import menu as menu_module
from . import qt as qt_module

# How often the tray asks the daemon what is going on. Two cadences: the menu
# is shut almost all of the time, and a shut menu only needs the icon to be
# right, which changes on the order of minutes. An open menu is being read
# right now, and its uptime and throughput lines are worth a second.
POLL_CLOSED_MS = 5000
POLL_OPEN_MS = 1000

# How long shutdown waits for the worker thread to finish whatever call it is
# inside. Bounded, and short: that call may be a 90-second daemon RPC (see
# ServiceBackend's own timeout), and Quit must not sit there. The thread is a
# daemon thread, so giving up here just means the interpreter will not wait
# for it either.
WORKER_JOIN_TIMEOUT = 2.0

# How long `Open catchfree` waits for a `catchfree web --daemon` it started to
# come up. That command blocks until the child has bound its socket AND
# finished its Talk2M login, so this has to cover a real login, not just a
# fork.
WEB_START_TIMEOUT = 120.0

# How many devices the tray remembers connecting to, for its own lifetime.
# See menu.recent_devices for why this is not persisted.
RECENT_MEMORY = 10

_STOP = object()


def _warn(where, exc):
    """A bug in a slot or a worker, on stderr rather than swallowed.

    Mirrors bridge.py's _diagnostic, including using str(exc) rather than
    repr(): the same redaction rules apply to anything this process prints,
    and repr() escapes text in a way that defeats a literal replace. Nothing
    secret should reach here -- the tray never handles a password -- but the
    habit is the point.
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
      _recent     device ids this tray has connected to, most recent first
    """

    def __init__(self, bridge, relay, worker, parent=None,
                 opener=None, launcher=None, web_argv=()):
        QObject.__init__(self, parent)
        self._bridge = bridge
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
        self._recent = []
        self._snapshot_in_flight = False
        self._state = menu_module.IDLE
        self._dark = None
        self._closed = False
        self._steps = bridge.steps()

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
        # Once there is a native window this should raise the window instead,
        # and `Open catchfree` keeps the browser. See the fleet-window task.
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

    def show(self):
        """Put the icon on the panel and start polling."""
        self._tray.show()
        self._timer.start()
        self.request_snapshot()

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
        _guard("shutdown.timer", self._timer.stop)
        _guard("shutdown.tray", self._tray.hide)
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
            lambda: _guard("disconnect", self._disconnect))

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
        open_action = self._menu.addAction("Open catchfree")
        open_action.triggered.connect(lambda: _guard("open", self._open_web))
        quit_action = self._menu.addAction("Quit")
        quit_action.triggered.connect(lambda: _guard("quit", self.quit))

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

    def _tick(self):
        # Uptime is recomputed from `since` on every tick with no round trip
        # (see menu.uptime_text), so an open menu counts up smoothly even
        # while a snapshot is still in flight.
        self._refresh_menu()
        self.request_snapshot()

    def _menu_opened(self):
        self._timer.setInterval(POLL_OPEN_MS)
        self._refresh_menu()
        self.request_snapshot()

    def _menu_closed(self):
        self._timer.setInterval(POLL_CLOSED_MS)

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
        self._refresh_menu()
        self._worker.submit("connect", lambda: self._bridge.connect(device_id))

    def _disconnect(self):
        self._worker.submit("disconnect", self._bridge.disconnect)

    def _remember(self, device_id):
        key = str(device_id)
        self._recent = [key] + [d for d in self._recent if d != key]
        del self._recent[RECENT_MEMORY:]

    def _on_activated(self, reason):
        """A click on the icon itself. Only the left one does anything.

        Qt reports the right click as Context and pops the context menu on
        its own, so acting on anything but Trigger here would open a browser
        at the same moment the menu appeared.
        """
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._open_web()

    def _open_web(self):
        """Open the browser UI, starting a `web --daemon` server if there is none.

        Submitted to the worker, not run here: finding a server is a file
        read, but starting one blocks for a whole Talk2M login.
        """
        self._worker.submit("open", self._open_web_blocking)

    def _open_web_blocking(self):
        """CALLED ON THE WORKER THREAD. Touches no widget.

        urlfile.find_running() is the one mechanism for "is a `catchfree web
        --daemon` up", shared with `web --open`/`--stop`; a second way to
        answer that question would be a second way to get it wrong.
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
        """
        try:
            payload = payload or {}
            if payload.get("status") == "fail":
                self._last_fail = payload
                self._pending = None
            elif payload.get("status") == "start" and self._steps \
                    and payload.get("step") == self._steps[0]:
                self._last_fail = None
                self._pending = None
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
            elif tag in ("connect", "disconnect"):
                self._pending = None
                if isinstance(result, dict) and not result.get("ok"):
                    self._notify(result.get("error") or {})
                # The state the daemon is in now is worth one call, whichever
                # way it went.
                self.request_snapshot()
            elif tag == "open" and isinstance(result, str) and result:
                # A string here is the one thing _open_web_blocking returns on
                # failure; an exception falls through to the warning below.
                self._notify({"message": result})
            if isinstance(result, Exception):
                _warn(tag, result)
            self._refresh_menu()
        except Exception as exc:                  # noqa: BLE001 - deliberate
            _warn("worker-done", exc)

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
    """Start `catchfree web --daemon`, blocking until it is serving.

    CALLED ON THE WORKER THREAD.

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
              ["web", "--daemon", "--no-browser"]
    try:
        subprocess.run(command, env=env, timeout=WEB_START_TIMEOUT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        _warn("web --daemon", exc)


def build(backend, account=None, user=None, password=None, sms_code=None,
          send_sms=False, opener=None, launcher=None, web_argv=()):
    """Wire a Tray to a backend. Everything but the event loop.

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
    """
    relay = EventRelay()
    worker = Worker()
    bridge = Bridge(backend, on_event=relay.post,
                    default_account=account, default_user=user)
    if account and user and password:
        bridge.startup_login(account, user, password,
                             sms_code=sms_code, send_sms=send_sms)
    return Tray(bridge, relay, worker, opener=opener, launcher=launcher,
                web_argv=web_argv)


def run(backend, account=None, user=None, password=None, sms_code=None,
        send_sms=False, verbose=False, argv=None, web_argv=()):
    """`catchfree gui`: the tray, until Quit. -> an exit code.

    Raises qt.Unavailable for the two failure modes that can still be raised
    at this point (the third, a Qt platform plugin that will not load, exits
    the process from inside Qt's own fatal handler -- see qt.py). cli.py turns
    it into one line on stderr and a non-zero exit.
    """
    app = qt_module.application(argv=argv, verbose=verbose)
    if not qt_module.tray_available():
        # MODE 3. Fatal only because the tray is the whole front end today.
        # WHEN THE FLEET WINDOW LANDS, THIS MUST OPEN THE WINDOW INSTEAD: skip
        # the tray, print one line saying there is none, and let Quit come
        # from the window. Exiting here rather than running on is deliberate;
        # a process with no icon and no window is invisible and, on a session
        # with no tray, unkillable from the desktop.
        raise qt_module.Unavailable(qt_module.REASON_TRAY, qt_module.TRAY_MESSAGE)
    tray = build(backend, account=account, user=user, password=password,
                 sms_code=sms_code, send_sms=send_sms, web_argv=web_argv)
    tray.show()
    heartbeat = _wire_ctrl_c(tray)
    try:
        return app.exec()
    finally:
        heartbeat.stop()
        tray.shutdown()


def _wire_ctrl_c(tray):
    """Make Ctrl-C in the terminal that started this quit the tray. -> the timer.

    Two halves, and both are needed. `app.exec()` is a C++ loop that does not
    return to the interpreter, so a Python signal handler installed here would
    not actually run until some other Qt event happened to cross back into
    Python -- which, for a tray sitting idle with its menu shut, could be
    minutes. A timer that does nothing five times a second gives the
    interpreter that chance, which is what turns the handler from theory into
    a working Ctrl-C.

    Quitting this way goes through Tray.quit() like the menu item does, so it
    obeys the same rule: the tunnel is not touched. That is also why an
    unclean death here would be survivable -- catchfreed holds the tunnel --
    but a clean one still releases the socket and stops the pump.

    signal.signal is only legal on the main thread; a caller running run() on
    another one gets the timer and no handler rather than an exception.
    """
    heartbeat = QTimer(tray)
    heartbeat.timeout.connect(lambda: None)
    heartbeat.start(200)
    try:
        signal.signal(signal.SIGINT, lambda *_args: tray.quit())
    except ValueError:
        pass
    return heartbeat

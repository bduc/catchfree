"""The fleet window: 280 customer sites, and the state of the one tunnel.

Imports PyQt6 at module scope, because a QMainWindow subclass cannot be
declared without it. Nothing imports this module directly -- `tray.py` does,
and `qt.front_end()` has already proved the binding is there by then -- so a box
with no Qt never reaches this file. See `desktop/__init__.py` for the layering.

THE THREE THREADS RULE IS TRAY.PY'S, UNCHANGED
------------------------------------------------------------------------
This window lives in the same process and the same GUI thread as the tray, and
it obeys the same rules that file's header sets out. It does so by the simplest
means available: **it never touches the Bridge at all.**

Everything the window can ask for -- connect, disconnect, open the browser,
quit -- leaves as a Qt signal, and `tray.py` is what turns those into
`Worker.submit(...)`. Everything the window shows arrives through
`update_state`/`push_event`, called by the tray on the GUI thread from the
slots that are already the far end of `Worker.done` and `EventRelay.event`.

That is the answer to "how do the window and the tray share state", and it was
chosen over the obvious alternative -- giving the window its own connections to
the same Worker and Relay -- for three reasons:

  * ONE OWNER. There is one Bridge, one daemon socket, and one poller. Two
    objects polling `snapshot()` on the same worker would queue behind each
    other for the length of a connect (tens of seconds; the daemon serves one
    request per connection at a time), which is exactly the stall
    `request_snapshot`'s in-flight guard exists to prevent.
  * ONE TAG NAMESPACE. `Worker.done` carries (tag, result) to every connected
    slot. A second subscriber inventing its own tags is a second thing to keep
    from colliding, forever.
  * ONE PLACE THAT CAN BE WRONG. The tray already derives "failed" from the
    event stream, remembers the pending device, and knows what the last
    snapshot said. A window deriving the same three independently is precisely
    the drift the spec warns about, one process in.

The cost is that the window cannot be driven without a tray object. That is
fine, and it is the shape of the thing: mode 3 (Qt runs, no system tray) still
builds a Tray -- it just never calls `show()` on the icon.

WHAT THIS WINDOW LOOKS LIKE
------------------------------------------------------------------------
Like a KDE application. Native fonts, native HiDPI, native keyboard, native
sort indicators, native selection, native accessibility -- a QTableView
announces a cell to a screen reader with its own column header, which is most
of what the web UI's `rowLabel()` had to hand-build. There is no stylesheet in
this file and there must not be one: the point of a native front end is that it
is not the web UI in a different box.

The ONE exception is colour that carries state -- the connection dot and the
five checklist markers -- and it does not come from here either. It comes from
`icon.py`'s palette, which is the tray's, which is the web UI's, and which
already follows the session's light/dark scheme. Colouring a state indicator is
what every native application does; restyling a QPushButton is not.
"""

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QGuiApplication, QKeySequence
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup,
                             QFormLayout, QFrame, QHBoxLayout, QHeaderView,
                             QLabel, QLineEdit, QPushButton, QSizePolicy,
                             QTableView, QVBoxLayout, QWidget)

from . import fleet as fleet_module
from . import icon as icon_module
from . import menu as menu_module
from .model import FleetModel, FleetProxy

# The window's own size when nothing has been remembered for it. Wide enough
# for eight columns without the description immediately eliding, tall enough
# that the table shows twenty-odd rows under the connection card -- a fleet
# list that shows six rows is a scroll bar with a table attached.
DEFAULT_SIZE = QSize(1180, 760)

# How many events the window keeps to derive the checklist from. The checklist
# only ever looks back to the last time the first step said "start", so this
# only has to be longer than one attempt; a connect emits on the order of tens
# of events plus openvpn's log lines, and 400 covers several attempts with room
# to spare. Bounded because it is fed by openvpn's stdout, which is unbounded.
EVENT_MEMORY = 400

# The starting width of every column that is NOT prose. These five hold values
# of a known shape -- a status word, a serial, a network, an age, a version --
# so a width that fits the longest of them is right for the whole fleet and
# stays right. The three prose columns (fleet.ELASTIC_COLUMNS: name,
# description, in use by) are not here: they take what is left, because there
# is no width that fits a customer's own name for a site.
DEFAULT_WIDTHS = {
    fleet_module.COL_STATUS: 90,
    fleet_module.COL_SERIAL: 110,
    fleet_module.COL_LAN: 140,        # 192.168.77.0/24
    fleet_module.COL_LAST_SEEN: 90,
    fleet_module.COL_FIRMWARE: 120,   # a version, plus room for the marker
}


def _dim(widget):
    """Mark a label as secondary text, using the palette rather than a colour.

    PlaceholderText is the role this theme already uses for "present, but not
    the thing you are reading", so it is legible on both schemes and follows a
    scheme change for free. A hex value here would be wrong on one of the two.
    """
    palette = widget.palette()
    palette.setColor(widget.foregroundRole(), palette.placeholderText().color())
    widget.setPalette(palette)
    return widget


class _Facts(QWidget):
    """A QFormLayout whose rows appear and disappear without being rebuilt.

    Both readouts in the connection card are (label, value) pairs where the set
    of labels varies -- `Overlaps` and `Route mode` only exist when there is a
    route conflict. Rebuilding the layout each time would churn widgets once a
    second and make the card flicker; hiding rows does not.

    Rows are created on first sight of a label and then only ever hidden, so
    this needs no list of labels declared up front and cannot fall out of step
    with the functions in fleet.py that produce the pairs.
    """

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self._form = QFormLayout(self)
        self._form.setContentsMargins(0, 0, 0, 0)
        self._form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self._rows = {}

    def set_pairs(self, pairs):
        wanted = {}
        for label, value in pairs:
            wanted[label] = value
            if label not in self._rows:
                caption = _dim(QLabel(label))
                value_label = QLabel("")
                value_label.setTextInteractionFlags(
                    Qt.TextInteractionFlag.TextSelectableByMouse)
                self._form.addRow(caption, value_label)
                self._rows[label] = (caption, value_label)
            caption, value_label = self._rows[label]
            value_label.setText(value)
            caption.setVisible(True)
            value_label.setVisible(True)
        for label, (caption, value_label) in self._rows.items():
            if label not in wanted:
                caption.setVisible(False)
                value_label.setVisible(False)


class _Checklist(QWidget):
    """The five connect steps, one row each: marker, label, what it said.

    Built once, from `Bridge.steps()`, and then only ever updated -- the same
    discipline `tray.py` applies to its menu, and for a related reason: this
    refreshes on every event during a connect, which is once per openvpn log
    line, and rebuilding five rows of widgets that often is visible.

    The message beside each step is the point of the whole element. A connect
    takes 5 to 20 seconds and can stall at any of the five, and "Waiting for
    Talk2M to see the tunnel" for fifteen seconds is a completely different
    problem from "Connecting Boulangerie Lambert" for fifteen seconds.
    """

    def __init__(self, steps, parent=None):
        QWidget.__init__(self, parent)
        self._steps = list(steps or ())
        self._rows = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        for step in self._steps:
            row = QWidget(self)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            marker = QLabel(fleet_module.STEP_GLYPHS[fleet_module.STEP_PENDING])
            marker.setFixedWidth(18)
            marker.setAlignment(Qt.AlignmentFlag.AlignCenter)
            caption = QLabel(fleet_module.step_label(step))
            caption.setMinimumWidth(190)
            message = _dim(QLabel(""))
            message.setSizePolicy(QSizePolicy.Policy.Ignored,
                                  QSizePolicy.Policy.Preferred)
            row_layout.addWidget(marker)
            row_layout.addWidget(caption)
            row_layout.addWidget(message, 1)
            layout.addWidget(row)
            self._rows[step] = (row, marker, caption, message)

    def apply(self, progress, dark):
        """Paint one pass of `fleet.step_progress()`. Never allocates a widget."""
        for step in self._steps:
            state, said = progress.get(step, (fleet_module.STEP_PENDING, ""))
            row, marker, caption, message = self._rows[step]
            marker.setText(fleet_module.STEP_GLYPHS.get(state, "?"))
            marker.setStyleSheet("color: %s;" % _step_colour(state, dark).name())
            message.setText(said)
            message.setToolTip(said)
            # Colour is never the only carrier: the row's accessible name says
            # the state in words, which is what a screen reader reads and what
            # a person who cannot separate amber from green gets.
            row.setAccessibleName("%s: %s" % (
                fleet_module.step_label(step),
                fleet_module.STEP_WORDS.get(state, state)))

    def texts(self):
        """(glyph, label, message) per step. For tests, and for nothing else."""
        return [(self._rows[step][1].text(), self._rows[step][2].text(),
                 self._rows[step][3].text()) for step in self._steps]


def _step_colour(state, dark):
    """One checklist marker's colour, out of the shared state palette.

    Not a palette of this file's own: `icon.py`'s DARK/LIGHT are the web UI's
    values, already used by the tray, and mapping the four step states onto the
    four tray states keeps one vocabulary across all three surfaces. A pending
    step is grey because it is not a state worth a colour, which is the same
    reason idle is grey on the panel.
    """
    return icon_module.state_color({
        fleet_module.STEP_DONE: menu_module.CONNECTED,
        fleet_module.STEP_ACTIVE: menu_module.CONNECTING,
        fleet_module.STEP_FAILED: menu_module.FAILED,
    }.get(state, menu_module.IDLE), dark)


class FleetWindow(QWidget):
    """The window. Emits intents, renders what it is given, owns no session.

    A QWidget and not a QMainWindow: this window has one central area, no
    toolbars and no dock widgets, and the two things QMainWindow would have
    brought -- a menu bar and a status bar -- are both better here as ordinary
    widgets in the layout. A global menu bar on Plasma would put File/Quit in
    the panel, detached from a window that is not the application's only one.
    """

    # (device_id, name). `object` rather than a typed signal because a device
    # id is whatever Talk2M sent -- an int through the daemon's JSON, a string
    # out of the settings file -- and PyQt would coerce a typed one.
    connect_requested = pyqtSignal(object, object)
    disconnect_requested = pyqtSignal()
    browser_requested = pyqtSignal()
    quit_requested = pyqtSignal()
    # True when the window becomes visible, False when it is hidden or closed.
    # The tray polls faster while someone is looking at this.
    visibility_changed = pyqtSignal(bool)

    def __init__(self, steps=(), hide_on_close=True, parent=None):
        QWidget.__init__(self, parent)
        # False in mode 3 (Qt runs, this session has no system tray). Closing
        # the window then has to end the application, because there would
        # otherwise be nothing left on screen and no way back -- an invisible
        # process with no icon and no window is the state the spec calls
        # unquittable. With a tray, closing must NOT quit: that is what a panel
        # application does, and the tunnel is the daemon's either way.
        self._hide_on_close = hide_on_close
        self._steps = list(steps or ())
        self._snapshot = None
        self._events = []
        self._last_fail = None
        self._pending = None
        self._dark = False
        self._selected_id = None

        self.setWindowTitle("catchfree")
        self.resize(DEFAULT_SIZE)

        self._model = FleetModel(self)
        self._proxy = FleetProxy(self)
        self._proxy.setSourceModel(self._model)

        layout = QVBoxLayout(self)
        layout.addWidget(self._build_card())
        layout.addLayout(self._build_filters())
        layout.addWidget(self._build_table(), 1)
        layout.addLayout(self._build_footer())

        self._build_shortcuts()
        self._refresh_dark()
        hints = QGuiApplication.styleHints()
        changed = getattr(hints, "colorSchemeChanged", None)
        if changed is not None:
            changed.connect(lambda *_a: self._on_scheme_changed())
        self.render()

    # -- construction

    def _build_card(self):
        card = QFrame(self)
        card.setFrameShape(QFrame.Shape.StyledPanel)
        outer = QVBoxLayout(card)

        head = QHBoxLayout()
        self._dot = QLabel("●")
        self._dot.setFixedWidth(18)
        self._dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._headline = QLabel("Not connected")
        font = self._headline.font()
        font.setBold(True)
        self._headline.setFont(font)
        self._detail = _dim(QLabel(""))
        head.addWidget(self._dot)
        head.addWidget(self._headline)
        head.addStretch(1)
        head.addWidget(self._detail)
        outer.addLayout(head)

        # The refusal line: a connect or disconnect the daemon turned down
        # answers with a fault and pushes no event at all, so there is nothing
        # in the checklist to see. Hidden until there is something to say.
        self._error = QLabel("")
        self._error.setWordWrap(True)
        self._error.setVisible(False)
        outer.addWidget(self._error)

        # The route-conflict note. Amber, and the backend's own sentence --
        # vpn.plan_routes made the decision and session.py wrote the words.
        self._conflict = QLabel("")
        self._conflict.setWordWrap(True)
        self._conflict.setVisible(False)
        outer.addWidget(self._conflict)

        self._checklist = _Checklist(self._steps, card)
        outer.addWidget(self._checklist)

        facts_row = QHBoxLayout()
        self._facts = _Facts(card)
        self._stats = _Facts(card)
        facts_row.addWidget(self._facts, 1)
        facts_row.addWidget(self._stats, 1)
        outer.addLayout(facts_row)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self._disconnect_button = QPushButton("Disconnect", card)
        self._disconnect_button.clicked.connect(self.disconnect_requested.emit)
        actions.addWidget(self._disconnect_button)
        outer.addLayout(actions)

        self._card = card
        return card

    def _build_filters(self):
        row = QHBoxLayout()
        self._search = QLineEdit(self)
        self._search.setPlaceholderText("Search name, description, serial or LAN")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._on_search)
        row.addWidget(self._search, 1)

        # Checkable buttons in an exclusive group: the native shape for "one of
        # four", it keeps arrow-key navigation between them, and it reads as a
        # filter bar rather than as four unrelated buttons.
        self._chips = QButtonGroup(self)
        self._chips.setExclusive(True)
        for mode, label in fleet_module.FILTERS:
            button = QPushButton(label, self)
            button.setCheckable(True)
            button.setProperty("filterMode", mode)
            if mode == fleet_module.FILTER_ALL:
                button.setChecked(True)
            self._chips.addButton(button)
            row.addWidget(button)
        self._chips.buttonClicked.connect(self._on_chip)

        self._count = _dim(QLabel(""))
        row.addWidget(self._count)
        return row

    def _build_table(self):
        table = QTableView(self)
        table.setModel(self._proxy)
        table.setSortingEnabled(True)
        table.sortByColumn(fleet_module.COL_NAME, Qt.SortOrder.AscendingOrder)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(
            table.fontMetrics().height() + 8)
        # The three prose columns share whatever is left; the five value
        # columns get a width that fits what they hold and keep it. Stretch on
        # the prose ones rather than ResizeToContents on everything, because
        # ResizeToContents measures every row -- 280 of them, on every model
        # reset -- to decide a width, which is real work for an answer that is
        # then wrong the moment one long site note arrives.
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        for column, width in DEFAULT_WIDTHS.items():
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            table.setColumnWidth(column, width)
        for column in fleet_module.ELASTIC_COLUMNS:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        table.doubleClicked.connect(lambda _index: self._connect_selected())
        table.activated.connect(lambda _index: self._connect_selected())
        table.selectionModel().selectionChanged.connect(
            lambda *_a: self._on_selection())
        self._table = table
        return table

    def _build_footer(self):
        row = QHBoxLayout()
        # The status line. Not a QStatusBar (this is not a QMainWindow) and not
        # a transient message: what it says is a fact about the selected row --
        # who would be disconnected, or why this one cannot be connected to at
        # all -- and a fact that expires after five seconds is a fact someone
        # will miss.
        self._status = _dim(QLabel(""))
        self._status.setWordWrap(True)
        row.addWidget(self._status, 1)

        # Permanent and uncloseable when it says anything: a window showing
        # five made-up devices must never be mistakable for a fleet.
        self._data_mark = QLabel("")
        row.addWidget(self._data_mark)

        self._connect_button = QPushButton("Connect", self)
        self._connect_button.setDefault(True)
        self._connect_button.clicked.connect(self._connect_selected)
        row.addWidget(self._connect_button)

        browser = QPushButton("Open in Browser", self)
        browser.clicked.connect(self.browser_requested.emit)
        row.addWidget(browser)

        # Quit lives on the tray icon, not in here. A panel application is
        # quit from its panel icon; a Quit button in the window invites
        # someone to end the whole application when all they wanted was to
        # put the window away, and closing already does that.
        #
        # The exception is mode 3, where Qt runs but this session has no
        # system tray: there is then no icon to quit from, and a window with
        # no way out is the "unquittable" state the spec forbids. That is the
        # same condition as _hide_on_close being false, so the two cannot
        # drift apart.
        self._quit_button = None
        if not self._hide_on_close:
            self._quit_button = QPushButton("Quit", self)
            self._quit_button.clicked.connect(self.quit_requested.emit)
            row.addWidget(self._quit_button)
        return row

    def _build_shortcuts(self):
        """The keyboard, wired the way a KDE application's is.

        Ctrl+Q is Quit everywhere on this desktop and must work whether or not
        there is a tray -- in mode 3 it and the Quit button are the only ways
        out, which is the condition the spec attaches to opening the window
        without a tray at all. Ctrl+F and Escape are the search box; Escape
        clearing a search is what every list with a filter does, and it must
        NOT close the window, which is the other thing Escape sometimes means.
        """
        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        quit_action.triggered.connect(self.quit_requested.emit)
        self.addAction(quit_action)

        find = QAction("Find", self)
        find.setShortcut(QKeySequence.StandardKey.Find)
        find.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        find.triggered.connect(self._search.setFocus)
        self.addAction(find)

        clear = QAction("Clear search", self)
        clear.setShortcut(QKeySequence(Qt.Key.Key_Escape))
        clear.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        clear.triggered.connect(self._search.clear)
        self.addAction(clear)

        close = QAction("Close window", self)
        close.setShortcut(QKeySequence.StandardKey.Close)
        close.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        close.triggered.connect(self.close)
        self.addAction(close)

    # -- what the tray feeds in, all of it on the GUI thread

    def update_state(self, snapshot, last_fail=None, pending=None):
        """Everything the tray knows, in one call. ON THE GUI THREAD.

        All three arguments are the tray's own state, handed over rather than
        re-derived here -- see this module's header. `last_fail` in particular:
        "failed" is not a state the session machine has, it is idle plus the
        memory of how it got there, and two objects reconstructing that from
        the same event stream is two objects that can disagree about whether
        the last attempt failed.

        One call and not three setters so this renders once per update, not
        once per field, on a path that runs on every event during a connect.
        """
        self._snapshot = snapshot or {}
        self._last_fail = last_fail
        self._pending = pending
        self.render()

    def push_event(self, payload):
        """Buffer one Bridge event. Does NOT render; update_state does.

        Kept in a bounded buffer and re-derived into checklist progress on
        every render, rather than accumulated into per-step state as events
        arrive: the same answer either way when they come in live, and the only
        one that is right for a window opened halfway through a connect, whose
        events arrive out of a replay.

        Bounded because the far end of this is openvpn's stdout, which is not.
        """
        self._events.append(payload or {})
        del self._events[:-EVENT_MEMORY]

    def set_error(self, error):
        """A refusal, straight out of a Bridge error envelope. None clears it."""
        error = error or {}
        message = error.get("message")
        hint = error.get("hint")
        self._error.setText("%s\n%s" % (message, hint) if hint else (message or ""))
        self._error.setVisible(bool(message))

    # -- rendering

    def render(self):
        """One pass from state to pixels. No RPC, no allocation to speak of.

        Cheap enough to run on every event during a connect, which is once per
        openvpn log line: the table is untouched unless the fleet actually
        changed (FleetModel.set_rows returns False otherwise), and everything
        else is setText on widgets that already exist.
        """
        snapshot = self._snapshot or {}
        state = menu_module.tray_state(snapshot, self._last_fail, self._pending)
        status = snapshot.get("status") or {}
        # Kept, because _on_selection needs it and must not re-derive it from
        # snapshot["state"] alone: that field is STALE for the whole of a
        # connect (see tray.py's _on_event), so a Connect button gated on it
        # stays clickable throughout an attempt already in flight.
        self._state = state

        self._dot.setStyleSheet(
            "color: %s;" % icon_module.state_color(state, self._dark).name())
        title, detail = menu_module.headline(snapshot, state, self._last_fail,
                                             pending_name=self._pending)
        self._headline.setText(title)
        self._detail.setText(detail)
        # Colour is never the only carrier of state, here as on the panel.
        self._card.setAccessibleName("Connection: %s, %s" % (state, title))

        progress = fleet_module.step_progress(self._events, self._steps)
        connecting = state == menu_module.CONNECTING
        # The local flag, never isVisible(): Qt answers "is this on screen",
        # so every child of a hidden window reports False regardless of what
        # setVisible() was just told. Reading it back here would skip the whole
        # update for a window sitting in the tray -- which then paints one
        # frame of a stale checklist the moment it is raised.
        checklist = connecting or state == menu_module.FAILED
        self._checklist.setVisible(checklist)
        if checklist:
            self._checklist.apply(progress, self._dark)
            count = fleet_module.step_count(progress, self._steps)
            if count and connecting:
                self._detail.setText(count)

        live = state in menu_module.LIVE_STATES
        self._facts.setVisible(live)
        self._stats.setVisible(live)
        if live:
            self._facts.set_pairs(fleet_module.connection_rows(status))
            self._stats.set_pairs(fleet_module.statistics_rows(snapshot.get("stats")))

        said = fleet_module.route_message(self._events, self._steps)
        conflict = status.get("conflict")
        if live and conflict:
            # Amber, never red, and never green either: the tunnel is up and
            # one subnet went to host routes. The backend's own sentence when
            # the event is still in the buffer; the bare fact when it is not
            # (this window can open long after the connect).
            self._conflict.setText(
                said or "%s overlaps a network you are already on; "
                        "that subnet is routed by host instead." % conflict)
            self._conflict.setStyleSheet(
                "color: %s;" % icon_module.state_color(menu_module.DEGRADED,
                                                       self._dark).name())
            self._conflict.setVisible(True)
        else:
            self._conflict.setVisible(False)

        self._disconnect_button.setVisible(menu_module.can_disconnect(snapshot))

        self._data_mark.setText(
            "" if fleet_module.is_real_data(snapshot) else fleet_module.FAKE_DATA_LABEL)

        connected_id = fleet_module.connected_device_id(snapshot)
        self._proxy.set_connected_id(connected_id)
        self._model.set_connected_id(connected_id)
        # Read BEFORE the model is touched. A reset clears the view's current
        # index, and whether the resulting selectionChanged reaches
        # _on_selection before or after this line is Qt's business, not
        # something to depend on -- so the id is in hand either way.
        wanted = self._selected_id
        if self._model.set_rows(snapshot.get("fleet") or []):
            self._restore_selection(wanted)
        self._update_count()
        self._on_selection()

    def _refresh_dark(self):
        app = QApplication.instance()
        self._dark = icon_module.is_dark(app) if app is not None else False

    def _on_scheme_changed(self):
        """Plasma switched between its light and dark schemes under a running
        window. The state colours have to follow, or the one thing on screen
        carrying state becomes the one thing that is illegible."""
        self._refresh_dark()
        self.render()

    def _update_count(self):
        shown = self._proxy.rowCount()
        total = self._model.rowCount()
        filtered = bool(self._proxy.search()) or self._proxy.chip() != fleet_module.FILTER_ALL
        # "42 / 280" only while something is filtering. A bare "280 / 280" is
        # two numbers where one would do, and it makes the interesting case
        # (a search that found nothing) look like the ordinary one.
        self._count.setText("%d / %d" % (shown, total) if filtered else str(total))

    # -- selection and actions

    def _selected_row(self):
        index = self._table.currentIndex()
        if not index.isValid():
            return None
        return self._proxy.row_at(index)

    def _restore_selection(self, device_id=None):
        """Put the cursor back on the device it was on, by id.

        By id and never by row number: a fleet refresh, a re-sort and a
        re-filter all renumber the rows, and a cursor restored to "row 12"
        after any of them is pointing at a different customer site. Silently
        dropped when the device is no longer in the list at all, which is the
        honest outcome -- there is nothing to select.
        """
        wanted = self._selected_id if device_id is None else device_id
        if wanted is None:
            return
        proxy_row = self._proxy.proxy_row_of(wanted)
        if proxy_row >= 0:
            self._table.selectRow(proxy_row)

    def _on_selection(self):
        row = self._selected_row()
        self._selected_id = None if row is None else row.get("id")
        if row is None:
            self._connect_button.setEnabled(False)
            self._connect_button.setToolTip("Select a device.")
            self._status.setText("")
            return
        reason = fleet_module.connect_reason(row)
        blocked = fleet_module.connect_blocked(row.get("status"))
        # Anything but "nothing is happening" is busy. FAILED counts as idle:
        # the session is back in State.IDLE and a retry is exactly what someone
        # looking at a failed attempt wants to do next.
        busy = self._state not in (menu_module.IDLE, menu_module.FAILED)
        self._connect_button.setEnabled(not blocked and not busy)
        if blocked:
            # The refusal is never silent. A greyed-out button with no
            # explanation is the most annoying thing a fleet list can do, and
            # the reason is one Talk2M would have given after a round trip.
            self._connect_button.setToolTip(reason)
        elif busy:
            self._connect_button.setToolTip(
                "Disconnect the current session first.")
        else:
            self._connect_button.setToolTip("Connect to %s." % (row.get("name") or "this device"))
        # The holder note wins the status line over the blocked reason: it is
        # the one that changes what a person does next. Silent for the device
        # this window is already connected to -- warning that connecting would
        # disconnect the connection on screen reads as a bug.
        connected_id = fleet_module.connected_device_id(self._snapshot)
        self._status.setText(fleet_module.holder_note(row, connected_id) or reason)

    def _connect_selected(self):
        row = self._selected_row()
        if row is None or not self._connect_button.isEnabled():
            return
        self.connect_requested.emit(row.get("id"), row.get("name"))

    def _on_search(self, text):
        self._proxy.set_search(text)
        self._update_count()
        self._restore_selection()

    def _on_chip(self, button):
        self._proxy.set_chip(button.property("filterMode"))
        self._update_count()
        self._restore_selection()

    # -- for the tray, and for tests

    def select_filter(self, mode):
        """Press one of the four chips programmatically."""
        for button in self._chips.buttons():
            if button.property("filterMode") == mode:
                button.setChecked(True)
                self._on_chip(button)
                return True
        return False

    def set_search_text(self, text):
        self._search.setText(text)

    def visible_rows(self):
        """The device ids currently on screen, in the order they are drawn."""
        return [self._proxy.device_id_at(row) for row in range(self._proxy.rowCount())]

    def raise_window(self):
        """Bring the window up and give it focus. What a left click does.

        showNormal() rather than show() so a minimised window comes back rather
        than staying minimised-but-visible-in-the-taskbar.

        UNDER WAYLAND, activateWindow() IS A REQUEST AND MAY BE IGNORED.
        A compositor will not let an application steal focus from whatever the
        person is typing into, which is correct behaviour and not something to
        work around; on Plasma the window is raised and its task-bar entry is
        marked as demanding attention instead. Nothing here depends on the
        focus actually arriving.
        """
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    # -- Qt events

    def showEvent(self, event):
        QWidget.showEvent(self, event)
        self.visibility_changed.emit(True)

    def hideEvent(self, event):
        QWidget.hideEvent(self, event)
        self.visibility_changed.emit(False)

    def closeEvent(self, event):
        """Closing this window does not end the application -- unless it is all
        there is.

        With a tray, this hides: that is what a panel application does, the
        icon is still there, and above all the tunnel belongs to `catchfreed`
        and is not this process's to drop. `qt.application()` already sets
        setQuitOnLastWindowClosed(False), so Qt would not quit here anyway;
        ignoring the event as well is what keeps the window itself alive rather
        than destroyed-and-rebuilt.

        Without a tray (mode 3) it quits, because there would otherwise be
        nothing on screen, nothing in the panel, and no way back -- the
        "invisible and unkillable from the desktop" state the spec refuses.
        Quit still goes through the tray's own quit(), which still does not
        touch the tunnel.
        """
        if self._hide_on_close:
            event.ignore()
            self.hide()
            return
        event.accept()
        self.quit_requested.emit()

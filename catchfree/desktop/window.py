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

WHAT IS UNDER THE TABLE
------------------------------------------------------------------------
A splitter, and in its lower half `logpane.LogPanel`: the selected site's own
Talk2M logbook, and this client's session log. See that module for what they
say and `_build_body` for why they are there rather than in a tab, a dock or a
second window. The one part of it that belongs to THIS file is the selection,
because the history pane follows the selection and a fetch costs a daemon RPC:
`_sync_device_log` is the debounce that keeps arrowing down 280 rows to one
call, and `device_log_requested` is how it asks -- an intent at the tray, like
every other thing this window wants, because this window still never touches
the Bridge.
"""

import html

from PyQt6.QtCore import QPointF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (QAction, QGuiApplication, QKeySequence, QPainter,
                         QPen, QPolygonF)
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup,
                             QFormLayout, QFrame, QHBoxLayout, QHeaderView,
                             QLabel, QLineEdit, QPushButton, QSizePolicy,
                             QSplitter, QTableView, QVBoxLayout, QWidget)

from . import fleet as fleet_module
from . import graph as graph_module
from . import icon as icon_module
from . import logpane as logpane_module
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

# How tall the log panel starts, in pixels, and the only number that decides
# how the window's height is shared.
#
# A HEIGHT AND NOT A RATIO, because a ratio is wrong at both ends. The log
# panel wants about eight lines: fewer is a slot, more is a waste of a pane
# nobody scrolls in (the browser UI is where a whole connect gets read end to
# end). The fleet table wants every pixel that is left -- it holds 280 rows and
# a bigger window should mean more of them on screen, not a taller log. So the
# panel keeps this height and the table takes all the growth AND all the
# shrink, which is exactly what QSplitter does with stretch factors of 1 and 0.
# Drag the handle to change it; the drag wins for the rest of the session.
LOG_PANEL_HEIGHT = 200

# How long the window waits, after the selection stops moving, before asking
# the daemon for a device's log.
#
# THIS IS THE WHOLE REASON ARROWING DOWN A 280-ROW TABLE IS NOT 280 RPCs. A
# device_log goes through the tray's single worker thread to a root daemon that
# serves one request per connection at a time, so a fetch per selection would
# not merely be wasteful -- it would queue the snapshot poll, and the next
# Connect click, behind a stack of logs for rows nobody stopped on. Long enough
# that held arrow keys (which repeat every 30-40 ms) issue nothing at all,
# short enough that a deliberate click feels answered.
LOG_FETCH_DEBOUNCE_MS = 250

# How tall one traffic sparkline is and how thick its trace is, in the
# widget's own logical pixels. 36 is style.css's `.spark-canvas` height, kept
# so the same minute of traffic reads at the same size in both front ends; the
# 1.5 is app.js's own lineWidth, for the same reason. A dot is what a run of
# ONE reading between two gaps is drawn as -- see _Spark.paintEvent.
SPARK_HEIGHT = 36
SPARK_LINE_WIDTH = 1.5
SPARK_DOT_RADIUS = 1.25
SPARK_COLUMN_GAP = 20        # style.css's --gap-l, between the two graphs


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


def _plain(label):
    """A QLabel that will never be talked into rendering markup.

    Qt's default text format is AutoText: it looks at the string, decides for
    itself whether it might be HTML, and switches to the rich-text engine if it
    thinks so. Almost every label in this window carries text this process did
    not write -- a device name, a site description, a fault message, whatever
    openvpn said -- so a site called "<b>Acme</b>" would come out bold and a
    line ending in an unclosed tag would come out mangled or empty.

    PlainText turns the guessing off. Same rule the browser UI holds with
    textContent (tests/js/markup.test.js), and the same rule logpane.py holds
    for the two log panes.
    """
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class _Facts(QWidget):
    """A QFormLayout whose rows appear and disappear without being rebuilt.

    Both readouts in the connection card are (label, value) pairs where the set
    of labels varies -- `Overlaps` and `Route mode` only exist when there is a
    route conflict. Rebuilding the layout each time would churn widgets once a
    second and make the card flicker; hiding rows does not.

    Rows are created on first sight of a label and then only ever hidden, so
    this needs no list of labels declared up front and cannot fall out of step
    with the functions in fleet.py that produce the pairs.

    THE ONE PLACE IN THIS WINDOW THAT RENDERS MARKUP, and it is worth saying
    why that is safe here and nowhere else. `_plain` exists because almost
    every label in this window carries text this process did not write -- a
    device name, a site description, whatever openvpn said -- and Qt's AutoText
    would render a site called "<b>Acme</b>" in bold. A link needs the
    rich-text engine, so exactly one row gets it, under three conditions:

      * `links` only ever names a label whose value `fleet.gateway_url` has
        already accepted as a bare IPv4 literal (see `fleet.connection_links`);
      * both halves of the anchor still go through `html.escape`, so a future
        caller that skips that validation gets an unclickable, correctly
        displayed string rather than a hole;
      * a row with no link is set back to PlainText, every time, so
        disconnecting cannot leave an anchor pointing at the site you left.

    The click leaves as a signal. `setOpenExternalLinks(True)` would be one
    line and would have Qt launch the browser straight from the widget -- which
    this window has no business doing (it holds no session and emits intents),
    and which a test driving the window could not intercept: it would open a
    real browser on the desktop of whoever ran the suite.
    """

    # The URL a click asked for. `object` rather than a typed signal, matching
    # every other intent in this file.
    link_activated = pyqtSignal(object)

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self._form = QFormLayout(self)
        self._form.setContentsMargins(0, 0, 0, 0)
        self._form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self._rows = {}

    def set_pairs(self, pairs, links=None):
        links = links or {}
        wanted = {}
        for label, value in pairs:
            wanted[label] = value
            if label not in self._rows:
                caption = _dim(QLabel(label))
                value_label = QLabel("")
                value_label.setTextInteractionFlags(
                    Qt.TextInteractionFlag.TextSelectableByMouse
                    | Qt.TextInteractionFlag.LinksAccessibleByMouse)
                # Never True. See the class docstring.
                value_label.setOpenExternalLinks(False)
                value_label.linkActivated.connect(self.link_activated.emit)
                self._form.addRow(caption, value_label)
                self._rows[label] = (caption, value_label)
            caption, value_label = self._rows[label]
            url = links.get(label)
            if url:
                value_label.setTextFormat(Qt.TextFormat.RichText)
                value_label.setText('<a href="%s">%s</a>'
                                    % (html.escape(url, quote=True),
                                       html.escape(value)))
            else:
                _plain(value_label)
                value_label.setText(value)
            caption.setVisible(True)
            value_label.setVisible(True)
        for label, (caption, value_label) in self._rows.items():
            if label not in wanted:
                caption.setVisible(False)
                value_label.setVisible(False)

    def clear(self):
        """Drop every row back to plain, empty text.

        Called the moment the tunnel is not up, for the same reason the traffic
        graph empties itself there: what this readout holds belongs to ONE
        session at ONE customer's site, and the Gateway row in particular holds
        a live link to that site's Ewon. Hiding the widget is not emptying it
        -- a hidden anchor is still an anchor, and nothing that makes this
        visible again should be able to show the last site's.
        """
        for _caption, value_label in self._rows.values():
            _plain(value_label)
            value_label.setText("")


class _Spark(QWidget):
    """One direction's last minute of throughput, painted with QPainter.

    A widget of its own, and that is the point of it: `update()` on this
    repaints THIS and nothing else. The card refreshes once a second while a
    tunnel is up and the window is open, and repainting the whole window --
    a table of 280 rows, a splitter, a log pane -- to move one line by a pixel
    would not be a graph, it would be a frame rate.

    It holds pixels and decides nothing. The segments arrive already worked
    out (`graph.plot`), in unit coordinates, and every rule about what they
    mean -- what is held, what a gap is, where the top of the axis comes from
    -- is in graph.py, where it can be tested with no display at all.

    No PNG and no bundled asset, the same reasoning as icon.py: a line and a
    hairline are two calls, and a painted one is crisp at whatever size the
    person drags the card to.
    """

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self._segments = ()
        self._dark = False
        self.setMinimumHeight(SPARK_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self):
        return QSize(160, SPARK_HEIGHT)

    def set_dark(self, dark):
        dark = bool(dark)
        if dark == self._dark:
            return False
        self._dark = dark
        self.update()
        return True

    def set_segments(self, segments):
        """The polylines to draw, in unit coordinates. -> True if anything moved.

        Compared before repainting: a tunnel sitting at a steady rate produces
        the same shape second after second only while nothing ages out of the
        buffer, but an idle window whose graph is empty produces it forever,
        and that case must cost nothing.
        """
        segments = tuple(tuple(segment) for segment in segments or ())
        if segments == self._segments:
            return False
        self._segments = segments
        self.update()
        return True

    def segments(self):
        """What is on screen, in unit coordinates. For tests, and nothing else."""
        return self._segments

    def paintEvent(self, _event):
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            width = self.width()
            height = self.height()
            ratio = self.devicePixelRatioF()

            # The floor the trace stands on. Without it a flat line at zero
            # and an empty graph look the same, and two sparklines side by
            # side with no shared edge read as two accidents rather than one
            # instrument. --border, because it separates rather than states.
            floor = QPen(icon_module.border_color(self._dark))
            floor.setWidthF(1.0 / (ratio if ratio > 0 else 1.0))
            painter.setPen(floor)
            base = graph_module.device_aligned(height - graph_module.PADDING, ratio)
            painter.drawLine(QPointF(0.0, base), QPointF(float(width), base))

            if not self._segments:
                return                  # nothing measured yet: blank, not a lie
            colour = icon_module.dim_color(self._dark)
            pen = QPen(colour)
            pen.setWidthF(SPARK_LINE_WIDTH)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            for segment in graph_module.to_pixels(self._segments, width, height):
                points = [QPointF(x, y) for x, y in segment]
                if len(points) == 1:
                    # A run of one: a single reading with a gap on both sides
                    # of it. drawPolyline of one point draws nothing at all,
                    # so it would silently disappear -- and a measurement that
                    # was actually taken is worth a mark.
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(colour)
                    painter.drawEllipse(points[0], SPARK_DOT_RADIUS,
                                        SPARK_DOT_RADIUS)
                    continue
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPolyline(QPolygonF(points))
        finally:
            # Explicit and in a finally, for icon.py's reason: a QPainter still
            # active when its device is collected is a Qt warning at best.
            painter.end()


class _TrafficGraph(QWidget):
    """The two sparklines on the connected card, and the minute behind them.

    Two, one per direction, because in and out are different questions: an
    Ewon pushing a file up while nothing comes down is a shape, and one line
    of "total" would hide it. Side by side and the same height, so the two are
    compared by eye -- which is only meaningful because each is labelled with
    its own peak (they scale independently; a shared axis would flatten the
    quiet direction into the baseline).

    Owns a `graph.TrafficHistory` and nothing else. Everything it renders was
    decided in graph.py; what is here is a layout, two labels and a repaint of
    two small widgets.
    """

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self._history = graph_module.TrafficHistory()
        self._dark = False
        self._sparks = {}
        self._peaks = {}
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # style.css's --gap-l between the two, and it is not decoration: each
        # column ends in its own right-aligned peak, so without a real gutter
        # "peak 935.5 KiB/s" and the next column's "↑ 60s" run together into
        # one phrase that belongs to neither graph. Seen in the first grab.
        layout.setSpacing(SPARK_COLUMN_GAP)
        for direction in graph_module.DIRECTIONS:
            column = QVBoxLayout()
            column.setSpacing(2)
            head = QHBoxLayout()
            head.setContentsMargins(0, 0, 0, 0)
            head.addWidget(_dim(QLabel(graph_module.label(direction))))
            head.addStretch(1)
            peak = _dim(QLabel(graph_module.peak_text(None)))
            self._peaks[direction] = peak
            head.addWidget(peak)
            column.addLayout(head)
            spark = _Spark(self)
            self._sparks[direction] = spark
            column.addWidget(spark)
            layout.addLayout(column, 1)
        self.refresh()

    def record(self, stats, now=None):
        """One poll's readings, then a repaint of the two lines only.

        ON THE GUI THREAD, from FleetWindow.push_stats and from nowhere else --
        which is what keeps this at one sample per POLL rather than one per
        event (an event arrives per openvpn log line, and sixty of those in a
        second would draw a minute of history in a second).

        `now` overrides the buffer's own monotonic clock, for the same reason
        menu.uptime_text and graph.plot take one: a minute of history takes a
        minute to happen, and no test is going to wait for it. It has to reach
        the refresh as well as the record -- a sample stored at an injected
        time and then aged against the real clock would be trimmed away the
        instant it arrived.
        """
        self._history.record(stats, now=now)
        self.refresh(now=now)

    def clear(self):
        """Forget the tunnel that just went down. Costs nothing when empty."""
        if self._history.clear():
            self.refresh()

    def set_dark(self, dark):
        dark = bool(dark)
        if dark == self._dark:
            return
        self._dark = dark
        for spark in self._sparks.values():
            spark.set_dark(dark)

    def refresh(self, now=None):
        """Recompute both lines from the buffer and repaint whichever moved.

        Also what ages a graph nobody has fed for a while: TrafficHistory.plot
        trims against the clock, so a window raised after ten minutes in the
        tray does not show a ten-minute-old trace pinned to the right edge for
        the second before the next poll lands.
        """
        for direction in graph_module.DIRECTIONS:
            segments, peak = self._history.plot(direction, now=now)
            self._peaks[direction].setText(graph_module.peak_text(peak))
            spark = self._sparks[direction]
            spark.set_segments(segments)
            # A painted line says nothing to a screen reader, so the peak --
            # the one number that makes the shape mean anything -- is said in
            # words as well. Same rule as the checklist's rows.
            spark.setAccessibleName(graph_module.accessible_text(direction, peak))

    def history(self):
        """The buffer itself. For tests, and for nothing else."""
        return self._history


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
            message = _dim(_plain(QLabel("")))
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
    # One device's Talk2M logbook, please. Emitted by the debounce timer and
    # by nothing else -- see _sync_device_log. `object` for the same reason as
    # above. The answer comes back through apply_device_log().
    device_log_requested = pyqtSignal(object)
    disconnect_requested = pyqtSignal()
    browser_requested = pyqtSignal()
    # The connected Ewon's own web page, asked for by clicking the Gateway
    # row. Distinct from browser_requested just above, which opens THIS
    # client's web UI: this one opens the device's. `object` for the same
    # reason as the rest -- it is a plain str and a typed signal would coerce
    # it. The tray does the opening; this window never does.
    device_page_requested = pyqtSignal(object)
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
        # The device the log panel is ABOUT, and the device a fetch has already
        # gone out for. Two fields and not one: the pane is switched to a new
        # site the instant the cursor lands on it, but the fetch waits out
        # LOG_FETCH_DEBOUNCE_MS first, and a tab switch back to a site already
        # asked for must not ask again. See _sync_device_log.
        self._log_device = None
        self._log_fetched = None
        # Never isVisible() -- that answers "is this on screen", so it reads
        # False for every child of a window sitting in the tray. Same trap the
        # checklist's own comment records, one widget further down.
        self._logs_shown = True
        # Whether this window is on screen at all, kept from showEvent and
        # hideEvent for the same reason and used for the same kind of thing:
        # the traffic graph records nothing while nobody is looking at it.
        self._shown = False

        self.setWindowTitle("catchfree")
        self.resize(DEFAULT_SIZE)

        self._model = FleetModel(self)
        self._proxy = FleetProxy(self)
        self._proxy.setSourceModel(self._model)

        self._log_timer = QTimer(self)
        self._log_timer.setSingleShot(True)
        self._log_timer.setInterval(LOG_FETCH_DEBOUNCE_MS)
        self._log_timer.timeout.connect(self._request_device_log)

        layout = QVBoxLayout(self)
        layout.addWidget(self._build_card())
        layout.addLayout(self._build_filters())
        layout.addWidget(self._build_body(), 1)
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
        self._headline = _plain(QLabel("Not connected"))
        font = self._headline.font()
        font.setBold(True)
        self._headline.setFont(font)
        self._detail = _dim(_plain(QLabel("")))
        head.addWidget(self._dot)
        head.addWidget(self._headline)
        head.addStretch(1)
        head.addWidget(self._detail)
        outer.addLayout(head)

        # The refusal line: a connect or disconnect the daemon turned down
        # answers with a fault and pushes no event at all, so there is nothing
        # in the checklist to see. Hidden until there is something to say.
        self._error = _plain(QLabel(""))
        self._error.setWordWrap(True)
        self._error.setVisible(False)
        outer.addWidget(self._error)

        # The route-conflict note. Amber, and the backend's own sentence --
        # vpn.plan_routes made the decision and session.py wrote the words.
        self._conflict = _plain(QLabel(""))
        self._conflict.setWordWrap(True)
        self._conflict.setVisible(False)
        outer.addWidget(self._conflict)

        self._checklist = _Checklist(self._steps, card)
        outer.addWidget(self._checklist)

        facts_row = QHBoxLayout()
        self._facts = _Facts(card)
        # Straight through as an intent. The window opens nothing itself.
        self._facts.link_activated.connect(self.device_page_requested)
        self._stats = _Facts(card)
        facts_row.addWidget(self._facts, 1)
        facts_row.addWidget(self._stats, 1)
        outer.addLayout(facts_row)

        # Under the numbers, not beside them: the readout answers "what is it
        # doing right now" and the graph answers "what has it been doing",
        # and the second question is only ever asked after the first.
        self._graph = _TrafficGraph(card)
        outer.addWidget(self._graph)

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

        # The log panel's own switch, here rather than among the footer's
        # buttons: this row is where the window's VIEW is controlled (what is
        # searched, which rows are kept, how many there are) and the footer is
        # where things are DONE (connect, disconnect, quit). Checkable, so it
        # says which way it is; checked at startup, because a pane nobody can
        # find is not a feature. Ctrl+L is the same switch -- see
        # _build_shortcuts.
        self._logs_button = QPushButton("Logs", self)
        self._logs_button.setCheckable(True)
        self._logs_button.setChecked(True)
        self._logs_button.setToolTip(
            "Show this device's history and the session log (Ctrl+L).")
        self._logs_button.toggled.connect(self._on_logs_toggled)
        row.addWidget(self._logs_button)
        return row

    def _build_body(self):
        """The fleet table, and under it the two log panes.

        A VERTICAL SPLITTER, and the choice was made against three others:

          * a second window -- two windows to arrange for one fleet, and a log
            that disappears behind the thing it is about.
          * a tab beside the table, so the fleet list is what you give up to
            read a site's history. Backwards: the point of the history is to
            decide what to do about the row you are looking at.
          * a QDockWidget, which brings floating, dragging to four edges and a
            title bar for free -- none of which anyone wants here, and all of
            which needs a QMainWindow this window deliberately is not.

        A splitter puts the two things in one view, at a ratio the person sets
        by dragging, and it is the shape every file manager, mail client and
        IDE on this desktop already uses for "a list, and detail about the
        selected row". The table gets the stretch, so growing the window grows
        the fleet list and not the log.

        NEITHER SIDE IS COLLAPSIBLE. Dragging the log shut would be a second
        way to hide it, disagreeing with the Logs button about which state it
        is in -- and a collapsed splitter section leaves a handle at the very
        edge of the window that is genuinely hard to grab back. One switch, one
        answer: the button hides, the splitter only ever resizes.
        """
        splitter = QSplitter(Qt.Orientation.Vertical, self)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_table())
        self._logs = logpane_module.LogPanel(splitter)
        self._logs.tab_changed.connect(lambda _index: self._sync_device_log())
        splitter.addWidget(self._logs)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        # The first number only has to be "more than the window will ever give
        # this": with stretch 1 against 0, QSplitter takes the whole difference
        # out of the table and leaves the panel at the height it was asked for.
        splitter.setSizes([DEFAULT_SIZE.height(), LOG_PANEL_HEIGHT])
        self._splitter = splitter
        return splitter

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
        self._status = _dim(_plain(QLabel("")))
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

        show_logs = QAction("Show logs", self)
        show_logs.setShortcut(QKeySequence("Ctrl+L"))
        show_logs.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        show_logs.triggered.connect(self._logs_button.toggle)
        self.addAction(show_logs)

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

    def push_stats(self, snapshot, now=None):
        """One POLL's statistics, for the traffic graph. ON THE GUI THREAD.

        Separate from update_state, and called from exactly one place -- the
        tray's `snapshot` worker reply -- because the two run at completely
        different rates. update_state runs once per EVENT, which during a
        connect is once per openvpn log line; recording there would draw a
        minute of history in a second and then claim it was a minute. A
        snapshot reply is one per poll, which is the 1 Hz this graph is
        scaled for.

        TWO THINGS STOP IT DOING ANY WORK AT ALL, and both matter:

          * a window nobody can see records nothing. The tray drops to the
            5-second cadence when this window is hidden (see _window_shown),
            so what would go in is not a 1 Hz series anyway -- and the buffer
            ages by the clock, so whatever is in it is correctly gone or
            correctly broken by the time anyone looks again.
          * a session that is not live records nothing, and render() empties
            the buffer besides. `tray_state` on the snapshot alone is enough
            here: `_last_fail` and `_pending` only ever produce FAILED or
            CONNECTING, neither of which is live.
        """
        if not self._shown:
            return False
        if menu_module.tray_state(snapshot) not in menu_module.LIVE_STATES:
            return False
        self._graph.record((snapshot or {}).get("stats"), now=now)
        return True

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

    def seed_events(self, rows):
        """Everything Bridge.logs() replayed, put in FRONT of the buffer.

        The daemon keeps the events this client has produced, and the window
        is usually built long after the interesting ones -- a login, or the
        connect that is currently up. Without this the session pane would be
        blank until the next thing happened, which for a tunnel that has been
        up since morning is "for the rest of the day".

        In front, and only what fits: these are older than anything already
        buffered, so appending them would put the past at the top of a pane
        that reads newest first. Called once, by the tray, right after it
        adopts this window; a live event that raced the reply lands twice at
        worst, which is one duplicate line in a log pane and not worth a
        sequence number to prevent.
        """
        rows = [row for row in (rows or ()) if isinstance(row, dict)]
        if not rows:
            return
        self._events[:0] = rows
        del self._events[:-EVENT_MEMORY]
        self._logs.set_events(self._events)

    def apply_device_log(self, device_id, result):
        """One device's Talk2M logbook, as answered. ON THE GUI THREAD.

        Handed straight to the panel, which is what drops it when it is stale
        -- see logpane.apply_device_log. Nothing else in this window moves: a
        refused or late log must not touch the table, the card or the tunnel.
        """
        return self._logs.apply_device_log(device_id, result)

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
        self._graph.setVisible(live)
        if live:
            self._facts.set_pairs(fleet_module.connection_rows(status),
                                  fleet_module.connection_links(status))
            self._stats.set_pairs(fleet_module.statistics_rows(snapshot.get("stats")))
            self._graph.set_dark(self._dark)
        else:
            # THE BUFFER IS EMPTIED THE MOMENT THE TUNNEL IS NOT UP. A
            # connection to another customer's site must never open onto the
            # shape of the last one's traffic, and a failed attempt must not
            # leave the minute before it on screen. Free when it is already
            # empty, which is every render of an idle window. The readout goes
            # with it, and for the same reason: its Gateway row carries a link
            # to the site this session has just left.
            self._facts.clear()
            self._graph.clear()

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

        # The session pane, from the same buffer the checklist is derived
        # from. Free when the pane is closed or the history tab is up: the
        # panel only rebuilds its document when it is actually being read (see
        # logpane._maybe_render_session), which matters because this line runs
        # once per openvpn log line during a connect.
        self._logs.set_dark(self._dark)
        self._logs.set_events(self._events)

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
        self._sync_device_log(row)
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

    # -- the device log: one fetch per site someone actually stopped on

    def _sync_device_log(self, row=None):
        """Keep the history pane pointed at the selected row. Asks at most once.

        Called from _on_selection -- which means from every render, which means
        once a second while the window is open -- and from the two things that
        can make an already-selected row worth asking about after all: the
        panel being switched on, and the history tab being brought forward.

        THREE GUARDS, and each stops a different flood:

          * the pane is only switched when the SELECTED ID CHANGES, so a poll
            that re-renders 280 unchanged rows asks for nothing.
          * the fetch waits out a single-shot timer that every selection change
            restarts, so arrowing through fifty rows issues one fetch, for the
            row the cursor stopped on, and none for the forty-nine it passed.
          * a device already asked for is not asked for again (_log_fetched),
            so switching tabs back and forth is free. Selecting away and back
            DOES ask again -- "what has happened at this site" is worth a fresh
            answer, which is app.js's rule for a re-expanded row.

        Nothing is fetched at all while the panel is hidden or the session log
        is the tab on screen. A device_log is a round trip to Talk2M through a
        root daemon; spending one on a pane nobody is looking at is exactly the
        kind of politeness this client owes an account it shares with people.
        """
        wanted = self._selected_id
        if wanted != self._log_device:
            self._log_device = wanted
            self._log_fetched = None
            self._log_timer.stop()
            if row is None and wanted is not None:
                row = self._selected_row()
            name = (row or {}).get("name") or ""
            self._logs.set_device(wanted, name)
        if wanted is None or not self._logs_wanted():
            return
        if self._log_fetched == wanted:
            return
        self._log_timer.start()

    def _logs_wanted(self):
        """Whether the history pane is on screen at all. Never isVisible()."""
        return self._logs_shown and self._logs.current_tab() == logpane_module.HISTORY_TAB

    def _request_device_log(self):
        """The debounce expired. The ONLY place device_log_requested is emitted."""
        device_id = self._log_device
        if device_id is None or not self._logs_wanted():
            return
        if self._log_fetched == device_id:
            return
        self._log_fetched = device_id
        self.device_log_requested.emit(device_id)

    def _on_logs_toggled(self, shown):
        self._logs_shown = bool(shown)
        self._logs.setVisible(self._logs_shown)
        self._logs.set_shown(self._logs_shown)
        self._sync_device_log()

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
        self._shown = True
        # Age the trace before it is looked at. The tray asks for a fresh
        # snapshot the moment this window appears, but that is a round trip to
        # a root daemon, and until it lands the graph would otherwise show
        # whatever was on it when the window went away -- pinned to the right
        # edge as if it were current.
        self._graph.refresh()
        self.visibility_changed.emit(True)

    def hideEvent(self, event):
        QWidget.hideEvent(self, event)
        self._shown = False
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

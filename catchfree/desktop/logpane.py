"""The two log panes at the bottom of the fleet window.

Imports PyQt6 at module scope, because a QWidget subclass cannot be declared
without it. Nothing imports this module directly -- `window.py` does, and
`qt.front_end()` has already proved the binding is there by then. Every
DECISION about what these panes say lives in `logs.py`, which needs no
toolkit; this file only draws it.

PRESENTATION ONLY, like `note.py` and window.py's own _Facts/_Checklist. No
Bridge, no Worker, no session, and no fetching: the window owns the selection
and therefore owns when to ask, the tray owns the Bridge and therefore owns
the asking, and this panel is handed the answer. See window.py's
`_sync_device_log` for the debounce that keeps arrowing down a 280-row table
from becoming 280 daemon RPCs.

A LOG LINE IS FREE TEXT WRITTEN BY OTHER PEOPLE AND BY TALK2M
------------------------------------------------------------------------
A QLabel interprets a subset of HTML by default -- Qt::mightBeRichText looks
at the string and switches to rich text on its own -- so a note somebody
ended with "<b>" would render as markup rather than as what they typed, and a
device named "<i>Acme</i>" would slant the pane's own heading. That is the Qt
analogue of the innerHTML rule the browser UI holds (tests/js/markup.test.js
feeds it a <script> tag and checks the characters survive), and it is held
here three ways:

  * the log itself is a QPlainTextEdit, which has no rich-text mode to be
    switched into. Its document is built with QTextCursor.insertText(), which
    inserts characters and nothing else; setHtml/insertHtml/appendHtml appear
    nowhere in this package, and a test asserts that.
  * every QLabel here is setTextFormat(PlainText) at construction, which turns
    the auto-detection off for good.
  * the timestamp is dimmed with a QTextCharFormat, not with markup.

NO STYLESHEET IN THIS FILE, and there must not be one -- window.py's rule,
for window.py's reason. The one thing that carries state, the refusal line's
colour, comes from `icon.py`'s shared palette and is applied through the
widget's QPalette, which is what a native application does and what follows a
light/dark scheme change for free.
"""

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QFontDatabase, QTextCharFormat, QTextCursor
from PyQt6.QtWidgets import (QButtonGroup, QHBoxLayout, QLabel, QPlainTextEdit,
                             QPushButton, QSizePolicy, QTabWidget, QVBoxLayout,
                             QWidget)

from . import icon as icon_module
from . import logs as logs_module
from . import menu as menu_module

HISTORY_TAB = 0
SESSION_TAB = 1

TAB_LABELS = ("History", "Session log")

# How many lines the session pane formats per repaint. The buffer behind it is
# already bounded (window.py's EVENT_MEMORY), and this pane is rebuilt on every
# event during a connect -- which is once per openvpn log line, about ten a
# second -- so what matters is that one repaint stays cheap. Nobody scrolls
# three hundred lines back in a pane this size; the browser UI is where a whole
# connect gets read end to end.
SESSION_LOG_LINES = 300


def _plain(label):
    """A QLabel that will never be talked into rendering markup.

    Called on every label in this file. See the module header: the text in
    them comes from Talk2M and from whoever typed a note, and Qt's AutoText
    would hand a line containing tags to its rich-text engine.
    """
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _paint(widget, color=True):
    """Colour a label's text. A QPalette rather than a stylesheet.

    See the module header for why there is no stylesheet in this file. `True`
    means the theme's own secondary text -- the role window.py's _dim uses, so
    "present, but not the thing you are reading" looks the same in both, and
    follows a scheme change for free. A QColor means that colour.
    """
    palette = widget.palette()
    palette.setColor(
        widget.foregroundRole(),
        palette.placeholderText().color() if color is True else color)
    widget.setPalette(palette)
    return widget


def _view():
    """One read-only monospace log view.

    QPlainTextEdit and not QLabel or QTextEdit, for three reasons and in this
    order: it has no rich-text mode at all (see the module header), it scrolls
    and word-wraps a 250-character maintenance note without any help, and its
    text can be selected and copied -- which is what someone does with a log
    line before pasting it into a ticket.
    """
    view = QPlainTextEdit()
    view.setReadOnly(True)
    view.setUndoRedoEnabled(False)      # nothing edits this; do not build a stack
    view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
    view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
    # Small enough that the window's own minimum size is still decided by the
    # fleet table, which is what the window is for.
    view.setMinimumHeight(48)
    return view


class LogPanel(QWidget):
    """Two tabs: the history of one site, and what this client is doing now.

    TABS RATHER THAN TWO PANES SIDE BY SIDE. A log line is long free text --
    the real fixture has a 250-character note with a newline in the middle of
    it -- so two columns at the window's minimum width would elide both of
    them to nothing. Tabs are also what makes the two read as the different
    things they are: you pick one, and each carries its own subject line.
    """

    # The visible tab changed. The window listens, because the history tab is
    # the only one whose contents cost a daemon RPC: nothing is fetched while
    # the session log is the one on screen.
    tab_changed = pyqtSignal(int)

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self._device_id = None
        self._outcome = logs_module.DEVICE_LOG_NONE
        self._events = []
        self._events_dirty = True
        self._source = logs_module.SOURCE_ALL
        self._dark = False
        # NEVER isVisible(): Qt answers "is this on screen", so every child of
        # a window sitting in the tray reports False whatever it was told. The
        # window sets this flag; see window.py's _on_logs_toggled.
        self._shown = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._tabs = QTabWidget(self)
        self._tabs.addTab(self._build_history(), TAB_LABELS[HISTORY_TAB])
        self._tabs.addTab(self._build_session(), TAB_LABELS[SESSION_TAB])
        self._tabs.currentChanged.connect(self._on_tab)
        layout.addWidget(self._tabs)

        self.set_device(None, "")
        self._render_session()

    # -- construction

    def _build_history(self):
        page = QWidget(self)
        box = QVBoxLayout(page)
        # The subject, so a pane that has scrolled away from the table still
        # says which of 280 sites this is the history of.
        #
        # Ignored horizontally, which is not cosmetic: a QLabel with word wrap
        # off reports its whole text as its MINIMUM width, so one customer with
        # a sixty-character site name would raise the floor on how narrow this
        # whole window can be made. Ignored means the label takes what it is
        # given and clips; window.py's _Checklist does the same to the message
        # beside each step, for the same reason. Nothing is lost -- the name is
        # in the table, in the row's tooltip and in the card.
        self._subject = _paint(_plain(QLabel("", page)), True)
        self._subject.setSizePolicy(QSizePolicy.Policy.Ignored,
                                    QSizePolicy.Policy.Preferred)
        box.addWidget(self._subject)
        self._history_note = _plain(QLabel("", page))
        self._history_note.setWordWrap(True)
        box.addWidget(self._history_note)
        self._history = _view()
        box.addWidget(self._history, 1)
        # Exactly one of these two is ever visible, and both take the whole of
        # the leftover height. Without the filler, hiding the log leaves a
        # QVBoxLayout with nothing hungry in it, so it spreads the slack over
        # the subject and the note instead -- which puts "no entries yet" in
        # the middle of an otherwise blank pane, floating, a long way from the
        # site name it is about.
        self._history_filler = QWidget(page)
        box.addWidget(self._history_filler, 1)
        return page

    def _build_session(self):
        page = QWidget(self)
        box = QVBoxLayout(page)
        row = QHBoxLayout()
        # Checkable buttons in an exclusive group, exactly like the fleet
        # window's own filter chips: one of three, arrow keys between them,
        # and it reads as a filter bar rather than as three loose buttons.
        self._sources = QButtonGroup(page)
        self._sources.setExclusive(True)
        for source, label in logs_module.SOURCES:
            button = QPushButton(label, page)
            button.setCheckable(True)
            button.setProperty("logSource", source)
            if source == logs_module.SOURCE_ALL:
                button.setChecked(True)
            self._sources.addButton(button)
            row.addWidget(button)
        self._sources.buttonClicked.connect(self._on_source)
        row.addStretch(1)
        self._session_note = _paint(_plain(QLabel("", page)), True)
        row.addWidget(self._session_note)
        box.addLayout(row)
        self._session = _view()
        box.addWidget(self._session, 1)
        return page

    # -- what the window tells this panel

    def set_shown(self, shown):
        """The panel was toggled on or off. Not a Qt visibility query -- see
        the flag's own comment."""
        self._shown = bool(shown)
        if self._shown:
            self._maybe_render_session()

    def set_dark(self, dark):
        """Follow the session's colour scheme. Only the refusal line uses it."""
        dark = bool(dark)
        if dark != self._dark:
            self._dark = dark
            self._paint_note()

    def set_device(self, device_id, name=""):
        """A different row is selected. Clears the pane and says it is asking.

        Called BEFORE the fetch, always: the pane must never show one site's
        history under another site's name, not even for the 250 milliseconds
        the debounce waits. `device_id` None is "nothing is selected", which is
        its own state and not an empty log.
        """
        self._device_id = device_id
        self._subject.setText(name or "")
        self._history.setPlainText("")
        if device_id is None:
            self._set_history_note(logs_module.DEVICE_LOG_NONE,
                                   logs_module.DEVICE_LOG_NONE_TEXT)
        else:
            self._set_history_note(logs_module.DEVICE_LOG_LOADING,
                                   logs_module.DEVICE_LOG_LOADING_TEXT)

    def apply_device_log(self, device_id, result):
        """One Bridge.device_log() answer. -> False when it was stale.

        STALE ANSWERS ARE DROPPED, NOT DRAWN. A device_log is an RPC to a root
        daemon that serves one request per connection at a time, so an answer
        can easily arrive after the selection has moved on -- during a connect
        it arrives tens of seconds later. Comparing the id it was asked for
        against the id the pane is about now is the same check app.js's
        loadDeviceLog() makes against ui.expanded, and it is the reason the
        device id makes the round trip through the worker's tag at all.

        Compared as strings because a device id is whatever Talk2M sent: an
        int through the daemon's JSON, a string out of a settings file. Every
        other id comparison in this package does the same.
        """
        if self._device_id is None or str(device_id) != str(self._device_id):
            return False
        outcome, lines, note = logs_module.device_log_state(result)
        self._fill(self._history, lines)
        self._set_history_note(outcome, note)
        return True

    def set_events(self, events):
        """The window's own event buffer. Read, never kept a private copy of.

        Cheap to call on every event during a connect, which is what happens:
        the pane is only rebuilt if it is actually on screen, so a connect with
        the panel closed or the history tab up costs one assignment per line.
        """
        self._events = events or []
        self._events_dirty = True
        self._maybe_render_session()

    # -- internals

    def _on_tab(self, index):
        if index == SESSION_TAB:
            self._maybe_render_session()
        self.tab_changed.emit(index)

    def _on_source(self, button):
        self._source = button.property("logSource")
        self._events_dirty = True
        self._maybe_render_session()

    def _maybe_render_session(self):
        if not self._events_dirty or not self._shown:
            return
        if self._tabs.currentIndex() != SESSION_TAB:
            return
        self._events_dirty = False
        self._render_session()

    def _render_session(self):
        lines = logs_module.session_log_lines(self._events, self._source,
                                              limit=SESSION_LOG_LINES)
        # setPlainText and not the cursor dance the history pane does: this
        # runs ten times a second while openvpn is talking, and one string is
        # what makes that free.
        #
        # KEEP THE READER'S PLACE. This used to jump to the top on every
        # render, so during a connect -- the one time anyone reads this pane --
        # scrolling back to an earlier line lasted until the next openvpn line
        # arrived, about a tenth of a second. The browser pane settled this
        # rule already: follow the newest only for someone who is already
        # there, and never yank the view from someone who is not.
        #
        # Anchored on the BOTTOM, not the top. The newest line is first here,
        # so an arriving line is prepended and every absolute position above it
        # shifts by one; the distance to the end does not move, because the
        # old lines are the ones that stay put.
        bar = self._session.verticalScrollBar()
        following = bar.value() <= 0
        from_bottom = bar.maximum() - bar.value()
        self._session.setPlainText("\n".join(lines))
        bar.setValue(0 if following else max(0, bar.maximum() - from_bottom))
        self._session_note.setText(
            logs_module.session_log_note(self._events, self._source))

    def _fill(self, view, lines):
        """Build a document out of characters. No markup path, ever.

        insertText() puts the string in verbatim -- a "<b>" is three
        characters and stays three characters. The timestamp is dimmed with a
        QTextCharFormat rather than by wrapping it in anything.
        """
        view.setPlainText("")
        if not lines:
            return
        dim = QTextCharFormat()
        dim.setForeground(view.palette().placeholderText().color())
        body = QTextCharFormat()
        cursor = view.textCursor()
        cursor.beginEditBlock()
        for index, raw in enumerate(lines):
            stamp, rest = logs_module.split_log_line(raw)
            if index:
                cursor.insertBlock()
            if stamp:
                cursor.insertText(stamp + " ", dim)
            cursor.insertText(rest, body)
        cursor.endEditBlock()
        view.moveCursor(QTextCursor.MoveOperation.Start)
        view.verticalScrollBar().setValue(0)

    def _set_history_note(self, outcome, note):
        self._outcome = outcome
        self._history_note.setText(note or "")
        self._history_note.setVisible(bool(note))
        # The log itself is hidden for everything but a real answer, so "no
        # entries" and "you may not read this" cannot be mistaken for each
        # other or for an empty box that is still loading.
        answered = outcome == logs_module.DEVICE_LOG_OK
        self._history.setVisible(answered)
        self._history_filler.setVisible(not answered)
        self._paint_note()

    def _paint_note(self):
        """The refusal line is the one thing here that carries state.

        Red, from icon.py's shared palette -- the tray's, and the web UI's --
        so it means what it means everywhere else in this application. Never
        the only carrier: the sentence beside it says what happened, which is
        what a screen reader reads and what someone who cannot separate red
        from grey gets.
        """
        if self._outcome == logs_module.DEVICE_LOG_REFUSED:
            _paint(self._history_note,
                   icon_module.state_color(menu_module.FAILED, self._dark))
        else:
            _paint(self._history_note, True)

    # -- for window.py, and for tests

    def current_tab(self):
        return self._tabs.currentIndex()

    def show_tab(self, index):
        self._tabs.setCurrentIndex(index)

    def device_id(self):
        return self._device_id

    def outcome(self):
        return self._outcome

    def history_text(self):
        return self._history.toPlainText()

    def history_note(self):
        return self._history_note.text()

    def session_text(self):
        return self._session.toPlainText()

    def session_note(self):
        return self._session_note.text()

    def source(self):
        return self._source

    def select_source(self, source):
        """Press one of the three filter buttons programmatically."""
        for button in self._sources.buttons():
            if button.property("logSource") == source:
                button.setChecked(True)
                self._on_source(button)
                return True
        return False

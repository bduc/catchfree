"""The disconnect note dialog: eCatcher's own "leave a message" prompt, native.

Offered once, after a *successful* disconnect -- never before it, never
instead of it, and never automatically. See CLAUDE.md's rules for
`Device.addLogLine`, the one write this whole project makes, and
app.js's own openNotePrompt()/noteForm()/saveNote()/skipNote(), which
already settled every rule this dialog follows:

  * Skip, Escape, and closing the dialog all write nothing, and are equally
    easy -- see reject() below, which is the one place all three land.
  * Save is disabled until there is something to save, and stays disabled
    while a write is in flight.
  * A failed write keeps the typed text on screen, says why, and leaves Save
    ready to try again -- nothing here clears the text box on a refusal.
  * The category list is the account's own (Bridge.log_categories()), never
    a hardcoded one; leaving "No category" selected sends an empty list, and
    the backend's own default_log_category() is what turns that into
    USERLOG (see backend.py) -- this dialog never preselects it itself.
  * The permanence warning sits right next to Save, in quiet text, because
    Save is the deliberate action and Skip is the easy one.

PRESENTATION ONLY, like window.py's _Facts/_Checklist: no Bridge, no Worker,
no session. tray.py is the only thing that constructs this dialog, submits
the write through Worker, and feeds the outcome back through
set_categories()/set_pending()/set_error(). See tray.py's own
_open_note_prompt for the wiring these signals exist to drive, and for why
the dialog is parentless rather than tied to the fleet window.
"""

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import (QComboBox, QDialog, QFormLayout, QHBoxLayout,
                             QLabel, QPlainTextEdit, QPushButton, QVBoxLayout)

# Rows tall enough to write a sentence or two without scrolling, cheap enough
# not to dominate a small dialog -- matches the browser prompt's own
# <textarea rows="3">.
MESSAGE_ROWS = 3


def _dim(widget):
    """Mark a label as secondary text, using the palette rather than a colour.

    The exact same few lines as window.py's own _dim -- duplicated rather
    than imported so this module stays as self-contained as _Facts/_Checklist
    already are; neither is a shared dependency worth naming for this size.
    """
    palette = widget.palette()
    palette.setColor(widget.foregroundRole(), palette.placeholderText().color())
    widget.setPalette(palette)
    return widget


class NoteDialog(QDialog):
    """One device's note prompt.

    Parentless and non-modal, on purpose -- see tray.py's _open_note_prompt.
    A tray-only session may have no fleet window at all (with_window=False),
    or may have one the person deliberately closed (window.py's own
    closeEvent hides rather than destroys it); tying this dialog's appearance
    to raising that window first would force it back open just to host a
    prompt, which is a bigger behaviour change than a note feature warrants.
    A standalone top-level dialog, shown and raised on its own, needs nothing
    from the window's state either way -- open, hidden, or never built.
    """

    # (message, category). message is already stripped; category is "" for
    # "no category chosen", which is what tray.py turns into an empty list --
    # see the module docstring for why that is not the same as inventing
    # USERLOG here.
    save_requested = pyqtSignal(str, str)
    # Skip, Escape, and closing the dialog all reach this one signal -- see
    # reject() below.
    skip_requested = pyqtSignal()
    # Ctrl+Q must keep working even while this dialog holds the focus (the
    # window's own WindowShortcut is scoped to the window's widget tree and
    # does not fire for a separate top-level dialog). See tray.py, which
    # connects this straight to Tray.quit() -- exactly what the window's own
    # Quit shortcut already does.
    quit_requested = pyqtSignal()

    def __init__(self, device_name, parent=None):
        QDialog.__init__(self, parent)
        self._device_name = device_name or "this device"
        self._pending = False
        self.setWindowTitle("Leave a note?")

        layout = QVBoxLayout(self)

        eyebrow = QLabel("Leave a note for %s?" % self._device_name, self)
        font = eyebrow.font()
        font.setBold(True)
        eyebrow.setFont(font)
        eyebrow.setWordWrap(True)
        layout.addWidget(eyebrow)

        self._message = QPlainTextEdit(self)
        self._message.setPlaceholderText("What happened at this site…")
        self._message.setTabChangesFocus(True)
        line_height = self._message.fontMetrics().lineSpacing()
        self._message.setFixedHeight(line_height * MESSAGE_ROWS + 16)
        self._message.textChanged.connect(self._update_save_enabled)
        layout.addWidget(self._message)

        form = QFormLayout()
        self._category = QComboBox(self)
        self._category.addItem("No category", "")
        form.addRow("Category", self._category)
        layout.addLayout(form)

        self._error = QLabel("", self)
        self._error.setWordWrap(True)
        self._error.setVisible(False)
        layout.addWidget(self._error)

        # Quiet, but plain, and closest to the button it governs: Save is the
        # deliberate action precisely because this is true. Same wording as
        # the browser's own prompt (app.js's noteForm()).
        self._warning = _dim(QLabel(
            "Saved to %s’s permanent Talk2M log, visible to everyone on "
            "the account. There is no way to edit or delete it afterwards."
            % self._device_name, self))
        self._warning.setWordWrap(True)
        layout.addWidget(self._warning)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self._skip_button = QPushButton("Skip", self)
        self._skip_button.clicked.connect(self.reject)
        actions.addWidget(self._skip_button)
        self._save_button = QPushButton("Save", self)
        self._save_button.setDefault(True)
        self._save_button.setEnabled(False)
        self._save_button.clicked.connect(self._on_save)
        actions.addWidget(self._save_button)
        layout.addLayout(actions)

        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        quit_action.triggered.connect(self.quit_requested.emit)
        self.addAction(quit_action)

        self._message.setFocus()

    # -- what tray.py tells this dialog, after a Bridge call it made

    def set_categories(self, categories):
        """The account's own list (Bridge.log_categories()), never invented.

        Rebuilds the combo box in place, keeping whatever was already chosen
        if it is still among the new options (it always will be for the one
        real caller -- this is asked once, before anyone has had a chance to
        pick anything -- but a no-op re-application must not reset a choice).
        """
        current = self._category.currentData()
        self._category.blockSignals(True)
        self._category.clear()
        self._category.addItem("No category", "")
        for name in categories or ():
            self._category.addItem(name, name)
        index = self._category.findData(current if current else "")
        self._category.setCurrentIndex(index if index >= 0 else 0)
        self._category.blockSignals(False)

    def set_pending(self, pending):
        """Mid-write: both buttons stop, exactly like the browser's own form."""
        self._pending = pending
        self._message.setReadOnly(pending)
        self._category.setEnabled(not pending)
        self._save_button.setText("Saving…" if pending else "Save")
        self._skip_button.setEnabled(not pending)
        self._update_save_enabled()

    def set_error(self, message):
        """A failed write's reason, or None/"" to clear it.

        Never touches self._message: the whole point is that the typed text
        survives a refusal untouched, ready for the next Save click.
        """
        self._error.setText(message or "")
        self._error.setVisible(bool(message))

    # -- internal

    def _update_save_enabled(self):
        self._save_button.setEnabled(
            not self._pending and bool(self._message.toPlainText().strip()))

    def _on_save(self):
        if self._pending:
            return
        message = self._message.toPlainText().strip()
        if not message:
            return   # defence in depth -- the button is already disabled for this
        category = self._category.currentData() or ""
        self.save_requested.emit(message, category)

    def reject(self):
        """Where Skip, Escape and the titlebar close button all land.

        QDialog's own default keyPressEvent (Escape) and closeEvent (the
        titlebar close button, and plain .close()) both call reject() --
        that is Qt's behaviour, not this file's -- so overriding it here is
        the one place that catches all three, plus the Skip button, which is
        wired to it directly. Nothing is ever written from any of them.
        """
        self.skip_requested.emit()
        QDialog.reject(self)

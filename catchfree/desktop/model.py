"""The fleet as a Qt table: a source model, and the proxy that sorts and filters it.

Imports PyQt6 at module scope, because a QAbstractTableModel subclass cannot be
declared without it. Nothing imports this module directly -- `window.py` does,
and `qt.front_end()` has already proved the binding is there by then -- so a box
with no Qt never reaches this file. See `desktop/__init__.py` for the layering.

THIS FILE DECIDES NOTHING. Every rule it applies -- which columns exist, what a
cell says, what the search matches, which rows a chip keeps, how a column sorts
-- lives in `fleet.py`, which is standard-library only and testable without a
toolkit. What is here is the Qt half: model indices, roles, reset signals, and
the two `QSortFilterProxyModel` hooks.

WHY A PROXY AND NOT A FILTERED LIST. Sorting and filtering 280 rows is not the
hard part; keeping a view honest across them is. QSortFilterProxyModel maps
indices both ways, keeps persistent indices valid, re-sorts on a source change,
emits the layout signals a QTableView needs to keep its selection and its
scroll position, and gives the header its sort indicator and its click
handling. Hand-rolling that is how a fleet list ends up connecting to the wrong
device after a re-sort -- which is the actual risk here, not milliseconds.
`filterAcceptsRow` and `lessThan` are that class's own documented extension
points; overriding them is using it, not replacing it.

WHAT IS PRECOMPUTED, AND WHY ONLY THAT. Two things are cached per row when the
fleet is set: the search haystack and the eight sort keys. Both are pure
functions of the row and neither goes stale. `filterAcceptsRow` runs once per
row per keystroke (280 x every character typed) and `lessThan` O(n log n) times
per header click, so those two are the only places in this window where
per-row work is on a hot path.

Cell TEXT is deliberately not cached: `Last seen` is relative to now and would
go stale the moment it was, and Qt only ever asks for the cells actually on
screen -- a few dozen -- so there is nothing to win.
"""

from PyQt6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication, QStyle

from . import fleet as fleet_module
from . import icon as icon_module


def _warning_icon():
    """The desktop's own "needs attention" icon, or a null QIcon.

    QStyle.standardIcon, so it is whatever this Plasma theme uses for a warning
    rather than a shape painted here -- the tray icon is painted because a panel
    icon has to carry state at 22 pixels with no label, and a table cell has a
    label. Null when there is no QApplication yet (nothing draws in that case
    either), because a QIcon() renders as nothing rather than raising.
    """
    app = QApplication.instance()
    if app is None:
        return QIcon()
    return app.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)


class FleetModel(QAbstractTableModel):
    """One row per device, `fleet.COLUMNS` columns, straight off Bridge.snapshot().

    The rows are the dicts `Backend.fleet()` produced, untouched -- `id`,
    `name`, `sn`, `description`, `lanIp`, `subnetMask`, `vpnIp`, `status`,
    `lastSeen`, `connectedUsers`, `firmware`, `firmwareStatus`. Nothing is
    normalised on the way in: a front end that rewrote its data would be a
    second version of it to keep in step with backend.py.

    `.get()` throughout, never `[...]`: a row from a daemon whose `fleet_rows()`
    predates a key -- `firmwareStatus` and `connectedUsers` are both recent --
    must render, not raise. That is the same tolerance `cli.format_firmware`
    already documents for the same rows.
    """

    # The device id, on every cell of the row. This is how a selection survives
    # a re-sort, a re-filter and a fleet refresh: the view never remembers a
    # row NUMBER, which means something different after every one of those.
    ID_ROLE = Qt.ItemDataRole.UserRole
    # The whole row dict, for a caller that needs more than a cell (the window's
    # Connect action needs the status and the name, not the text under the
    # cursor).
    ROW_ROLE = Qt.ItemDataRole.UserRole + 1

    def __init__(self, parent=None):
        QAbstractTableModel.__init__(self, parent)
        self._rows = []
        self._search = []      # one lowercased haystack per row, same order
        self._keys = []        # one tuple of len(COLUMNS) sort keys per row
        self._icon = None
        self._dots = {}
        self._dots_dark = None
        self._connected_id = None

    # -- the data going in

    def set_connected_id(self, device_id):
        """Which device THIS session holds a tunnel to. None when idle.

        Drawn in bold, which is what a native table uses for "this is the one"
        -- not a green row. Green would be the web UI's own vocabulary in a
        place where the desktop already has one, and a whole row of coloured
        text is the sort of thing that looks fine on one Plasma scheme and
        illegible on the other.

        Emits dataChanged for the row that stopped being it and the row that
        started, rather than resetting: a tunnel coming up must not throw away
        the scroll position of someone reading the list while it does.
        """
        if device_id == self._connected_id:
            return
        previous, self._connected_id = self._connected_id, device_id
        for identifier in (previous, device_id):
            source_row = self.source_row_of(identifier)
            if source_row >= 0:
                self.dataChanged.emit(
                    self.index(source_row, 0),
                    self.index(source_row, self.columnCount() - 1),
                    [Qt.ItemDataRole.FontRole])

    def set_rows(self, rows):
        """Replace the fleet. -> True when anything actually changed.

        The equality check is not an optimisation looking for a problem: the
        window polls once a second while it is visible, and `Bridge.snapshot()`
        answers with the fleet it already holds, so the overwhelmingly common
        call is "the same 280 rows again". A model reset costs the view its
        selection and its scroll position, and doing that once a second to a
        person mid-scroll through a customer list is not a performance
        complaint, it is the window being unusable.

        Comparing 280 dicts is a few hundred microseconds and is measured (see
        the tests); it is cheaper than the reset it avoids by orders of
        magnitude.

        A real change is a full reset rather than a computed diff. The fleet
        only changes on a fresh login or an explicit fleet() call -- rare, and
        never mid-scroll -- so a diff would be a lot of index arithmetic, and
        the bugs in it would be exactly the "connected to the wrong device"
        class this file exists to avoid. The window restores the selection by
        id afterwards, which is correct for a reordered fleet in a way that
        restoring a row number would not be.
        """
        rows = list(rows or [])
        if rows == self._rows:
            return False
        self.beginResetModel()
        self._rows = rows
        self._search = [fleet_module.search_text(row) for row in rows]
        self._keys = [tuple(fleet_module.sort_key(row, column)
                            for column in range(len(fleet_module.COLUMNS)))
                      for row in rows]
        self.endResetModel()
        return True

    # -- the data coming out

    def rows(self):
        return list(self._rows)

    def row_at(self, source_row):
        """The row dict behind a SOURCE row number, or None. Never raises.

        Source, not proxy: a caller holding a proxy index must map it first.
        Getting that backwards is the classic proxy bug, so the name says which.
        """
        if 0 <= source_row < len(self._rows):
            return self._rows[source_row]
        return None

    def search_at(self, source_row):
        """The precomputed search haystack for a source row. "" when out of range."""
        if 0 <= source_row < len(self._search):
            return self._search[source_row]
        return ""

    def sort_value(self, source_row, column):
        """The precomputed sort key for one cell. A dead-last value when unknown."""
        if 0 <= source_row < len(self._keys) and 0 <= column < len(fleet_module.COLUMNS):
            return self._keys[source_row][column]
        return (0, "")

    def source_row_of(self, device_id):
        """The source row number holding `device_id`, or -1. Compared as strings,
        because a device id crosses the daemon socket as JSON and comes back an
        int, while the same id remembered in the settings file is text."""
        if device_id is None:
            return -1
        wanted = str(device_id)
        for index, row in enumerate(self._rows):
            if str(row.get("id")) == wanted:
                return index
        return -1

    # -- QAbstractTableModel

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(fleet_module.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(fleet_module.COLUMNS):
                return fleet_module.COLUMNS[section]
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        # Selectable and enabled, never editable: nothing in this window writes
        # to Talk2M through a cell, and an accidentally editable fleet list is
        # a control that promises something it cannot do.
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def _status_icon(self, status):
        """One QIcon per status, not per row: 280 rows, six statuses.

        Rebuilt when the colour scheme flips, because the palette it is
        painted from is the session's -- see icon.state_color.
        """
        app = QApplication.instance()
        dark = icon_module.is_dark(app) if app is not None else False
        if dark != self._dots_dark:
            self._dots = {}
            self._dots_dark = dark
        if status not in self._dots:
            self._dots[status] = icon_module.device_icon(status, dark)
        return self._dots[status]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        row = self.row_at(index.row())
        if row is None:
            return None
        column = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            return fleet_module.cell_text(row, column, self._connected_id)
        if role == Qt.ItemDataRole.ToolTipRole:
            return fleet_module.row_tooltip(row, self._connected_id)
        if role == self.ID_ROLE:
            return row.get("id")
        if role == self.ROW_ROLE:
            return row
        if role == Qt.ItemDataRole.DecorationRole and column == fleet_module.COL_STATUS:
            # The same dot the web UI draws, from the same palette, so the two
            # front ends do not disagree about what green means. Offline
            # returns None -- no decoration, no space reserved for one, which
            # is what "offline draws nothing" has to mean here. The word stays
            # in the cell beside it: a desktop table has room for it, and it is
            # what a screen reader reads.
            return self._status_icon(row.get("status"))
        if role == Qt.ItemDataRole.DecorationRole and column == fleet_module.COL_FIRMWARE:
            # Only an explicit True earns the marker -- see display.security_flag.
            # "We do not know" (every field None, which is what a device the
            # firmware calls never mentioned gets) is not "no update needed",
            # and it is not a warning either.
            if fleet_module.security_flag(row):
                if self._icon is None:
                    self._icon = _warning_icon()
                return self._icon
            return None
        if role == Qt.ItemDataRole.FontRole:
            # The tunnel this session holds. Decided by the session's own
            # device and never by the row's vpnIp, which Talk2M fills in for
            # devices there is no tunnel to at all -- keying off that painted
            # most of a real fleet as connected once.
            if self._connected_id is not None \
                    and str(row.get("id")) == str(self._connected_id):
                app = QApplication.instance()
                if app is not None:
                    font = app.font()
                    font.setBold(True)
                    return font
            return None
        if role == Qt.ItemDataRole.ForegroundRole and column == fleet_module.COL_STATUS:
            # Dimmed from the SESSION's palette, never a colour named here: an
            # unreachable device should recede, and PlaceholderText is the role
            # this theme already uses for "present but not actionable". A
            # hardcoded grey would be illegible on one of the two schemes.
            if fleet_module.connect_blocked(row.get("status")):
                app = QApplication.instance()
                if app is not None:
                    return app.palette().placeholderText()
            return None
        return None


class FleetProxy(QSortFilterProxyModel):
    """Search, chip and sort over a FleetModel.

    The search box and the chip COMBINE -- both apply, neither replaces the
    other. That is app.js's rule and it is the only one that does not surprise
    anyone: typing into the box while Online is pressed narrows the online
    devices, it does not silently show offline ones again.
    """

    def __init__(self, parent=None):
        QSortFilterProxyModel.__init__(self, parent)
        self._needle = ""
        self._chip = fleet_module.FILTER_ALL
        self._connected_id = None
        self.setDynamicSortFilter(True)

    # -- what to keep

    def set_search(self, text):
        """The search box. Lowercased and trimmed once here, not per row."""
        needle = str(text or "").strip().lower()
        if needle != self._needle:
            self._needle = needle
            self.invalidateFilter()

    def set_chip(self, mode):
        if mode != self._chip:
            self._chip = mode
            self.invalidateFilter()

    def set_connected_id(self, device_id):
        """Which device THIS session holds -- the Connected chip needs it.

        Compared as a string wherever it is used (see FleetModel.source_row_of),
        so this stores whatever it was given rather than coercing and losing
        None.
        """
        if device_id != self._connected_id:
            self._connected_id = device_id
            if self._chip == fleet_module.FILTER_CONNECTED:
                self.invalidateFilter()

    def search(self):
        return self._needle

    def chip(self):
        return self._chip

    def filterAcceptsRow(self, source_row, _parent):
        model = self.sourceModel()
        if model is None:
            return True
        row = model.row_at(source_row)
        if row is None:
            return False
        if not fleet_module.chip_matches(row, self._chip, self._connected_id):
            return False
        # The haystack is precomputed; without it this rebuilds six strings per
        # row per keystroke, which at 280 rows is the one measurable cost in
        # this window.
        return fleet_module.matches(row, self._needle, model.search_at(source_row))

    # -- how to order

    def lessThan(self, left, right):
        """Ordered by fleet.sort_key, never by the displayed text.

        Displayed text would sort "45s" before "6d" before "3m" -- alphabetical
        and meaningless. The keys are tuples, compared here in Python rather
        than through a sortRole and Qt's own QVariant comparison, which has no
        ordering for a Python tuple.
        """
        model = self.sourceModel()
        if model is None:
            return False
        return model.sort_value(left.row(), left.column()) < \
            model.sort_value(right.row(), right.column())

    # -- mapping, named so a caller cannot get the direction wrong

    def device_id_at(self, proxy_row):
        """The device id at a PROXY row number, or None."""
        index = self.index(proxy_row, 0)
        if not index.isValid():
            return None
        return self.data(index, FleetModel.ID_ROLE)

    def row_at(self, proxy_index):
        """The row dict behind a PROXY index, or None."""
        if proxy_index is None or not proxy_index.isValid():
            return None
        return self.data(proxy_index.siblingAtColumn(0), FleetModel.ROW_ROLE)

    def proxy_row_of(self, device_id):
        """Where `device_id` currently sits in the VIEW, or -1 when filtered out."""
        model = self.sourceModel()
        if model is None:
            return -1
        source_row = model.source_row_of(device_id)
        if source_row < 0:
            return -1
        proxy_index = self.mapFromSource(model.index(source_row, 0))
        return proxy_index.row() if proxy_index.isValid() else -1

"""The fleet window, its model and its proxy, driven for real against a QApplication.

Everything here runs under QT_QPA_PLATFORM=offscreen, forced in setUpModule and
then asserted -- a Qt test that quietly fell back to the session's real platform
would open a window on the person's desktop, and would stop testing the thing
this file exists to test: the offscreen plugin genuinely reports
`isSystemTrayAvailable()` false, which is how "Qt runs but there is no tray"
gets exercised on a machine that has a perfectly good tray.

Skipped whole when PyQt6 is absent, so the suite still runs on a bare box.

The Qt-free half -- what a column says, what the search matches, what `isMe`
means -- is tests/test_desktop_fleet.py. What is here is what only Qt can
answer: that the model and the proxy actually put those decisions on screen,
that a selection survives a re-sort, that the checklist advances during a real
connect, and that closing the window does not take the application with it.
"""

import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock

from catchfree.backend import (FAKE_DEVICE_LOG, FAKE_DEVICES, FakeBackend,
                               log_block)
from catchfree.errors import Fault, Talk2MError
from catchfree.session import Event, State

APP = None
Qt = None
QSystemTrayIcon = None
fleet_module = None
logpane_module = None
logs_module = None
model_module = None
qt_module = None
tray_module = None
window_module = None
CONFIG_HOME = None
PREVIOUS_CONFIG_HOME = None

# What the real account looks like. The window is built for ~280 customer
# sites, and every measurement and every filter count below is taken at that
# size rather than at the five canned devices' -- a table that is fine with
# five rows and unusable with 280 is a table nobody has actually tested.
FLEET_SIZE = 280

# The five connect steps, from the state machine rather than a copy.
from catchfree.session import STEPS as SESSION_STEPS


def setUpModule():
    global APP, Qt, QSystemTrayIcon
    global fleet_module, logpane_module, logs_module, model_module
    global qt_module, tray_module, window_module
    global CONFIG_HOME, PREVIOUS_CONFIG_HOME

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    try:
        from PyQt6.QtCore import Qt as QtNamespace
        from PyQt6.QtWidgets import QSystemTrayIcon as QtTrayIcon
    except ImportError:
        raise unittest.SkipTest("PyQt6 is not installed")

    from catchfree.desktop import fleet as fleet_mod
    from catchfree.desktop import logpane as logpane_mod
    from catchfree.desktop import logs as logs_mod
    from catchfree.desktop import model as model_mod
    from catchfree.desktop import qt as qt_mod
    from catchfree.desktop import tray as tray_mod
    from catchfree.desktop import window as window_mod

    Qt = QtNamespace
    QSystemTrayIcon = QtTrayIcon
    fleet_module = fleet_mod
    logpane_module = logpane_mod
    logs_module = logs_mod
    model_module = model_mod
    qt_module = qt_mod
    tray_module = tray_mod
    window_module = window_mod
    APP = qt_mod.application(argv=["catchfree-tests"])
    if APP.platformName() != "offscreen":
        raise unittest.SkipTest(
            "a QApplication already exists on the %r platform; refusing to draw "
            "on a real desktop" % APP.platformName())

    # tray.build() reads the recent-device list and a connect writes it back,
    # both in ~/.config/catchfree/config.json. No test in this project touches
    # a real home directory.
    CONFIG_HOME = tempfile.mkdtemp(prefix="catchfree-window-tests-")
    PREVIOUS_CONFIG_HOME = os.environ.get("XDG_CONFIG_HOME")
    os.environ["XDG_CONFIG_HOME"] = CONFIG_HOME


def tearDownModule():
    if PREVIOUS_CONFIG_HOME is None:
        os.environ.pop("XDG_CONFIG_HOME", None)
    else:
        os.environ["XDG_CONFIG_HOME"] = PREVIOUS_CONFIG_HOME
    if CONFIG_HOME:
        shutil.rmtree(CONFIG_HOME, ignore_errors=True)


def big_fleet(count=FLEET_SIZE):
    """`count` devices, the five canned ones first.

    Wraps FAKE_DEVICES rather than replacing it, so the three cases those five
    stand for -- a security update pending, a holder Talk2M could not name, a
    colliding LAN -- are still in every fleet measured here.
    """
    devices = [dict(device) for device in FAKE_DEVICES]
    for index in range(len(devices), count):
        online = index % 7 != 0
        security = index % 11 == 0
        devices.append({
            "id": 1000 + index,
            "name": "Site %03d" % index,
            "sn": "21%02d-%04d" % (index % 12 + 1, 1000 + index),
            "description": "line %d" % (index % 4 + 1),
            "lanIp": "10.%d.%d.1" % (index // 250, index % 250),
            "subnetMask": "255.255.255.0",
            "online": online,
            "lastSeenAge": None if index % 37 == 0 else (index * 137) % (40 * 86400),
            "connectedUsers": [58204] if index % 23 == 0 else [],
            "firmware": "10.2s0" if security else "13.2s0",
            "firmwareStatus": {
                "status": 2 if security else 1,
                "statusText": "Security update available" if security else "Up to date",
                "securityUpgradeAvailable": security,
            },
        })
    return devices


def rows_of(devices):
    """The fleet rows a FakeBackend over `devices` answers with."""
    backend = FakeBackend(delay=0, devices=devices)
    backend.login("acme", "ann", "secret")
    return backend.fleet()


class ModelTestCase(unittest.TestCase):
    def model_with(self, devices=None):
        model = model_module.FleetModel()
        model.set_rows(rows_of(devices if devices is not None else FAKE_DEVICES))
        return model


class FleetModelTests(ModelTestCase):
    def test_it_holds_the_rows_it_was_given_untouched(self):
        model = self.model_with()
        self.assertEqual(model.rowCount(), len(FAKE_DEVICES))
        self.assertEqual(model.columnCount(), len(fleet_module.COLUMNS))
        self.assertEqual(sorted(model.row_at(0).keys()),
                         sorted(rows_of(FAKE_DEVICES)[0].keys()))

    def test_the_headers_are_the_column_titles(self):
        model = self.model_with()
        for column, title in enumerate(fleet_module.COLUMNS):
            self.assertEqual(
                model.headerData(column, Qt.Orientation.Horizontal,
                                 Qt.ItemDataRole.DisplayRole),
                title)

    def test_every_cell_of_every_row_renders_and_never_blank(self):
        model = self.model_with(big_fleet())
        for source_row in range(model.rowCount()):
            for column in range(model.columnCount()):
                index = model.index(source_row, column)
                text = model.data(index, Qt.ItemDataRole.DisplayRole)
                self.assertIsInstance(text, str)
                self.assertNotEqual(text, "")

    def test_the_device_id_is_on_every_cell_of_the_row(self):
        # This is how a selection survives a re-sort: the view never remembers
        # a row NUMBER, which means something different afterwards.
        model = self.model_with()
        for column in range(model.columnCount()):
            self.assertEqual(model.data(model.index(0, column), model.ID_ROLE),
                             model.row_at(0)["id"])

    def test_nothing_is_editable(self):
        model = self.model_with()
        flags = model.flags(model.index(0, 0))
        self.assertFalse(bool(flags & Qt.ItemFlag.ItemIsEditable))
        self.assertTrue(bool(flags & Qt.ItemFlag.ItemIsSelectable))

    def test_only_a_real_security_flag_gets_a_decoration(self):
        model = self.model_with()
        marked = []
        for source_row in range(model.rowCount()):
            index = model.index(source_row, fleet_module.COL_FIRMWARE)
            if model.data(index, Qt.ItemDataRole.DecorationRole) is not None:
                marked.append(model.row_at(source_row)["name"])
        # PUMP-7 is the one canned device with a security upgrade pending.
        # OVEN-12's firmwareStatus is all None -- "we do not know" -- and must
        # NOT be marked; that is the distinction the flag exists to keep.
        self.assertEqual(marked, ["PUMP-7"])

    def test_the_row_this_session_holds_is_bold_and_only_that_one(self):
        model = self.model_with()
        self.assertIsNone(model.data(model.index(0, 0), Qt.ItemDataRole.FontRole))
        held = model.row_at(2)["id"]
        model.set_connected_id(held)
        bold = [model.row_at(r)["id"] for r in range(model.rowCount())
                if model.data(model.index(r, 0), Qt.ItemDataRole.FontRole) is not None]
        self.assertEqual(bold, [held])
        # And it moves rather than accumulating.
        model.set_connected_id(model.row_at(0)["id"])
        self.assertIsNone(model.data(model.index(2, 0), Qt.ItemDataRole.FontRole))
        model.set_connected_id(None)
        self.assertIsNone(model.data(model.index(0, 0), Qt.ItemDataRole.FontRole))

    def test_the_connected_row_says_this_session_not_your_other_one(self):
        model = self.model_with()
        held = next(r for r in range(model.rowCount())
                    if any(h.get("isMe") for h in model.row_at(r)["connectedUsers"]))
        index = model.index(held, fleet_module.COL_HOLDER)
        self.assertEqual(model.data(index, Qt.ItemDataRole.DisplayRole),
                         "your other session")
        model.set_connected_id(model.row_at(held)["id"])
        self.assertEqual(model.data(index, Qt.ItemDataRole.DisplayRole),
                         "this session")

    def test_a_tunnel_coming_up_does_not_reset_the_model(self):
        # Someone reading the list must not lose their scroll position because
        # a colleague's tunnel changed the bold row.
        model = self.model_with()
        resets = []
        model.modelReset.connect(lambda: resets.append(True))
        model.set_connected_id(model.row_at(1)["id"])
        self.assertEqual(resets, [])

    def test_an_unreachable_row_is_dimmed_from_the_sessions_own_palette(self):
        model = self.model_with()
        offline = next(r for r in range(model.rowCount())
                       if model.row_at(r)["status"] == "offline")
        online = next(r for r in range(model.rowCount())
                      if model.row_at(r)["status"] == "online")
        index = model.index(offline, fleet_module.COL_STATUS)
        self.assertIsNotNone(model.data(index, Qt.ItemDataRole.ForegroundRole))
        self.assertIsNone(model.data(model.index(online, fleet_module.COL_STATUS),
                                     Qt.ItemDataRole.ForegroundRole))

    def test_setting_the_same_rows_again_is_not_a_reset(self):
        # The window polls once a second and the fleet almost never changes.
        # A reset costs the view its selection and its scroll position, so
        # doing it on every poll would make the window unusable mid-scroll.
        # A DIFFERENT list object with equal content, which is exactly what
        # Bridge.snapshot() hands over on every poll (it returns list(...)).
        rows = rows_of(big_fleet())
        model = model_module.FleetModel()
        model.set_rows(rows)
        resets = []
        model.modelReset.connect(lambda: resets.append(True))
        self.assertFalse(model.set_rows([dict(row) for row in rows]))
        self.assertEqual(resets, [])
        self.assertTrue(model.set_rows(rows_of(FAKE_DEVICES)))
        self.assertEqual(len(resets), 1)

    def test_an_id_is_found_whatever_type_it_arrived_as(self):
        model = self.model_with()
        identifier = model.row_at(0)["id"]
        self.assertEqual(model.source_row_of(identifier), 0)
        self.assertEqual(model.source_row_of(str(identifier)), 0)
        self.assertEqual(model.source_row_of("no-such-device"), -1)
        self.assertEqual(model.source_row_of(None), -1)

    def test_a_row_from_a_daemon_that_predates_a_key_still_renders(self):
        model = model_module.FleetModel()
        model.set_rows([{"id": 7, "name": "OLD", "status": "online"}])
        for column in range(model.columnCount()):
            self.assertIsInstance(
                model.data(model.index(0, column), Qt.ItemDataRole.DisplayRole), str)


class FleetProxyTests(ModelTestCase):
    def proxy_over(self, devices=None):
        model = self.model_with(devices)
        proxy = model_module.FleetProxy()
        proxy.setSourceModel(model)
        return model, proxy

    def test_a_full_fleet_loads(self):
        _model, proxy = self.proxy_over(big_fleet())
        self.assertEqual(proxy.rowCount(), FLEET_SIZE)

    def test_each_chip_keeps_what_it_promises(self):
        model, proxy = self.proxy_over(big_fleet())
        counts = {}
        for mode, _label in fleet_module.FILTERS:
            proxy.set_chip(mode)
            counts[mode] = proxy.rowCount()
        rows = model.rows()
        self.assertEqual(counts["all"], len(rows))
        self.assertEqual(counts["online"],
                         sum(1 for r in rows if r["status"] == "online"))
        self.assertEqual(counts["offline"],
                         sum(1 for r in rows if fleet_module.connect_blocked(r["status"])))
        self.assertEqual(counts["connected"],
                         sum(1 for r in rows if r["connectedUsers"]))
        # The four are not a partition, but All must contain every one of them.
        self.assertEqual(counts["all"], FLEET_SIZE)
        self.assertGreater(counts["online"], 0)
        self.assertGreater(counts["offline"], 0)
        self.assertGreater(counts["connected"], 0)

    def test_the_search_and_the_chip_combine_rather_than_replace(self):
        _model, proxy = self.proxy_over(big_fleet())
        proxy.set_search("site 0")
        with_search = proxy.rowCount()
        proxy.set_chip("online")
        both = proxy.rowCount()
        self.assertLess(both, with_search)
        self.assertGreater(both, 0)
        for row in range(both):
            index = proxy.index(row, 0)
            device = proxy.row_at(index)
            self.assertEqual(device["status"], "online")
            self.assertIn("site 0", fleet_module.search_text(device))

    def test_the_connected_chip_includes_the_tunnel_this_session_holds(self):
        model, proxy = self.proxy_over()
        free = next(r for r in model.rows() if not r["connectedUsers"])
        proxy.set_chip("connected")
        before = proxy.rowCount()
        proxy.set_connected_id(free["id"])
        self.assertEqual(proxy.rowCount(), before + 1)

    def test_sorting_is_by_the_key_not_by_the_displayed_text(self):
        model, proxy = self.proxy_over(big_fleet())
        proxy.sort(fleet_module.COL_LAST_SEEN, Qt.SortOrder.DescendingOrder)
        seen = [proxy.row_at(proxy.index(row, 0))["lastSeen"]
                for row in range(proxy.rowCount())]
        known = [value for value in seen if value]
        self.assertEqual(known, sorted(known, reverse=True))
        # Unknowns are all at one end, never scattered through the middle.
        self.assertEqual(seen[:len(known)], known)

    def test_sorting_by_firmware_answers_what_needs_attention(self):
        model, proxy = self.proxy_over(big_fleet())
        proxy.sort(fleet_module.COL_FIRMWARE, Qt.SortOrder.AscendingOrder)
        flagged = sum(1 for r in model.rows()
                      if (r["firmwareStatus"] or {}).get("securityUpgradeAvailable"))
        self.assertGreater(flagged, 0)
        for row in range(flagged):
            device = proxy.row_at(proxy.index(row, 0))
            self.assertTrue(device["firmwareStatus"]["securityUpgradeAvailable"])

    def test_a_device_can_be_located_in_the_view_after_a_sort(self):
        model, proxy = self.proxy_over(big_fleet())
        wanted = model.rows()[137]["id"]
        proxy.sort(fleet_module.COL_NAME, Qt.SortOrder.AscendingOrder)
        first = proxy.proxy_row_of(wanted)
        proxy.sort(fleet_module.COL_NAME, Qt.SortOrder.DescendingOrder)
        second = proxy.proxy_row_of(wanted)
        self.assertNotEqual(first, second)
        self.assertEqual(proxy.device_id_at(second), wanted)
        # Filtered out of the view entirely: -1, not a wrong row.
        proxy.set_search("no-such-site-anywhere")
        self.assertEqual(proxy.proxy_row_of(wanted), -1)

    def test_filtering_280_rows_costs_a_fraction_of_a_millisecond(self):
        # Not a benchmark with a number to beat -- a guard against the shape of
        # the cost changing. The haystack is precomputed per row; if that ever
        # stops being true, six string builds per row per keystroke at 280 rows
        # will make this fail rather than merely feel slow.
        _model, proxy = self.proxy_over(big_fleet())
        needles = ["s", "si", "sit", "site", "site 0", "site 01", "zzz", ""]
        rounds = 20
        start = time.perf_counter()
        for _ in range(rounds):
            for needle in needles:
                proxy.set_search(needle)
                proxy.rowCount()
        each = (time.perf_counter() - start) / (rounds * len(needles))
        self.assertLess(each, 0.050,
                        "a keystroke over %d rows took %.1f ms" % (FLEET_SIZE, each * 1000))


class WindowTestCase(unittest.TestCase):
    """A real Tray, a real Bridge, a real window, over a fake backend."""

    def build(self, backend=None, devices=None, hide_on_close=True, show=True):
        """A tray and its window. Shown by default, because a hidden window's
        children all report isVisible() False whatever their own state is --
        Qt asks "is this on screen", not "would this be drawn" -- so nothing
        about the card could be asserted otherwise. Offscreen, so nothing
        appears on the person's desktop.
        """
        backend = backend if backend is not None else FakeBackend(
            delay=0, devices=devices if devices is not None else big_fleet())
        self.backend = backend
        tray, window = tray_module.build(
            backend, account="acme", user="ann", password="secret",
            opener=lambda url: self.opened.append(url),
            launcher=lambda: self.launched.append(True),
            hide_on_close=hide_on_close)
        self.addCleanup(tray.shutdown)
        self.tray = tray
        self.window = window
        if show:
            window.show()
            APP.processEvents()
        return tray, window

    def setUp(self):
        self.opened = []
        self.launched = []
        # Its own settings file per test: the recent-device list is persisted
        # now, and one test's connects must not show up in the next one's menu.
        self._config = tempfile.mkdtemp(prefix="catchfree-window-case-")
        self.addCleanup(shutil.rmtree, self._config, True)
        self._previous_config = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = self._config
        self.addCleanup(self._restore_config)

    def _restore_config(self):
        if self._previous_config is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self._previous_config

    def settle(self, rounds=2):
        for _ in range(rounds):
            self.assertTrue(self.tray._worker.wait_idle(20.0), "worker did not go idle")
            APP.processEvents()

    def pump_until(self, predicate, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            APP.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return False


class WindowRendersTheFleetTests(WindowTestCase):
    def test_the_whole_fleet_loads_and_every_filter_counts(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.assertEqual(self.window._model.rowCount(), FLEET_SIZE)
        counts = {}
        for mode, _label in fleet_module.FILTERS:
            self.assertTrue(self.window.select_filter(mode))
            counts[mode] = self.window._proxy.rowCount()
        self.assertEqual(counts["all"], FLEET_SIZE)
        self.assertEqual(counts["online"] + counts["offline"], FLEET_SIZE)
        self.assertGreater(counts["connected"], 0)

    def test_search_narrows_the_current_filter_and_the_count_says_so(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window.select_filter("online")
        online = self.window._proxy.rowCount()
        self.window.set_search_text("Site 01")
        APP.processEvents()
        narrowed = self.window._proxy.rowCount()
        self.assertLess(narrowed, online)
        self.assertEqual(self.window._count.text(), "%d / %d" % (narrowed, FLEET_SIZE))
        for device_id in self.window.visible_rows():
            row = next(r for r in self.window._model.rows()
                       if r["id"] == device_id)
            self.assertEqual(row["status"], "online")

    def test_an_unfiltered_table_shows_one_number_not_two(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.assertEqual(self.window._count.text(), str(FLEET_SIZE))

    def test_clicking_a_header_reorders_the_view(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window._table.sortByColumn(fleet_module.COL_NAME,
                                        Qt.SortOrder.AscendingOrder)
        ascending = self.window.visible_rows()
        self.window._table.sortByColumn(fleet_module.COL_NAME,
                                        Qt.SortOrder.DescendingOrder)
        self.assertEqual(self.window.visible_rows(), list(reversed(ascending)))

    def test_the_selection_survives_a_re_sort_and_a_fleet_refresh(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window._table.selectRow(5)
        APP.processEvents()
        chosen = self.window._selected_id
        self.assertIsNotNone(chosen)
        self.window._table.sortByColumn(fleet_module.COL_SERIAL,
                                        Qt.SortOrder.DescendingOrder)
        APP.processEvents()
        # A brand-new fleet object, equal in content: the model must not reset,
        # and the cursor must still be on the same customer site.
        self.window.update_state(dict(self.tray._snapshot))
        APP.processEvents()
        self.assertEqual(self.window._selected_id, chosen)

    def test_the_selection_survives_a_fleet_that_genuinely_changed(self):
        # The other half, and the one that actually resets the model: a row
        # somewhere else in the list changed, so every row number is suspect
        # and only the id can put the cursor back.
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window._table.sortByColumn(fleet_module.COL_LAST_SEEN,
                                        Qt.SortOrder.DescendingOrder)
        self.window._table.selectRow(9)
        APP.processEvents()
        chosen = self.window._selected_id
        self.assertIsNotNone(chosen)

        snapshot = dict(self.tray._snapshot)
        rows = [dict(row) for row in snapshot["fleet"]]
        rows[200]["description"] = "renamed by somebody else"
        snapshot["fleet"] = rows
        resets = []
        self.window._model.modelReset.connect(lambda: resets.append(True))
        self.window.update_state(snapshot)
        APP.processEvents()
        self.assertEqual(len(resets), 1, "the model should have reset")
        self.assertEqual(self.window._selected_id, chosen)

    def test_a_device_that_left_the_fleet_leaves_nothing_selected(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window._table.selectRow(0)
        APP.processEvents()
        gone = self.window._selected_id
        snapshot = dict(self.tray._snapshot)
        snapshot["fleet"] = [row for row in snapshot["fleet"] if row["id"] != gone]
        self.window.update_state(snapshot)
        APP.processEvents()
        self.assertNotEqual(self.window._selected_id, gone)
        self.assertFalse(self.window._connect_button.isEnabled())

    def test_the_fake_backend_announces_itself_permanently(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.assertIn("Fake data", self.window._data_mark.text())


class ConnectRefusalTests(WindowTestCase):
    def test_an_offline_device_cannot_be_connected_and_says_why(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window.select_filter("offline")
        self.window._table.selectRow(0)
        APP.processEvents()
        row = self.window._selected_row()
        self.assertTrue(fleet_module.connect_blocked(row["status"]))
        self.assertFalse(self.window._connect_button.isEnabled())
        self.assertIn(row["status"], self.window._connect_button.toolTip())
        # And clicking anyway does nothing at all.
        asked = []
        self.window.connect_requested.connect(lambda *a: asked.append(a))
        self.window._connect_selected()
        self.assertEqual(asked, [])

    def test_a_held_device_says_who_would_be_disconnected(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window.set_search_text("PUMP-7")
        APP.processEvents()
        self.window._table.selectRow(0)
        APP.processEvents()
        self.assertIn("Jan Peeters", self.window._status.text())
        self.assertIn("disconnect them", self.window._status.text())

    def test_your_own_other_session_is_named_as_yours(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window.set_search_text("OVEN-12")
        APP.processEvents()
        self.window._table.selectRow(0)
        APP.processEvents()
        note = self.window._status.text()
        self.assertIn("Your own Talk2M user", note)
        self.assertIn("disconnect it", note)
        # Held, but perfectly connectable -- knocking your own session off is
        # a consequence, not a refusal.
        self.assertTrue(self.window._connect_button.isEnabled())

    def test_nothing_selected_is_a_disabled_button_with_a_reason(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.assertFalse(self.window._connect_button.isEnabled())
        self.assertIn("Select", self.window._connect_button.toolTip())


class HeldConnectBackend(FakeBackend):
    """A backend whose connect() is still running until the test says stop.

    The alternative -- a zero-delay fake, or a small sleep -- makes a race
    rather than a test: connect() finishes almost at once, so an event pushed
    afterwards arrives at a card that is already CONNECTED and draws no
    checklist at all. That failed about one run in three. A blocked connect
    puts the session deterministically in the state the assertion is about.
    """

    def __init__(self, *args, **kwargs):
        FakeBackend.__init__(self, *args, **kwargs)
        self.entered = threading.Event()
        # NOT called `release`: Backend.release() is a method every backend
        # has, and bridge.close() calls it on the way out. An attribute of
        # that name would shadow it with a threading.Event, and the failure
        # is silent -- _diagnostic turns "'Event' object is not callable"
        # into one line on stderr and the release never happens.
        self.proceed = threading.Event()

    def connect(self, device_id):
        self.entered.set()
        self.proceed.wait(10.0)
        return FakeBackend.connect(self, device_id)


class ConnectThroughTheWindowTests(WindowTestCase):
    def test_a_hidden_window_still_tracks_the_connect_it_missed(self):
        # Qt answers "is this on screen", so every child of a hidden window
        # reports isVisible() False. render() must decide from its own state,
        # not read that back -- or a window sitting in the tray during a
        # connect paints one frame of a stale checklist when it is raised.
        backend = HeldConnectBackend(delay=0, devices=big_fleet())
        self.build(backend, show=False)
        self.tray.request_snapshot()
        self.settle()
        self.tray.connect_device(1, "MACHINE-042")
        # The worker is now inside connect() and stays there, so the session
        # is genuinely mid-connect while the event below is delivered.
        self.assertTrue(backend.entered.wait(10.0), "connect never started")
        self.addCleanup(backend.proceed.set)
        # Exactly what the daemon pushes, through the real Bridge pump and the
        # real queued signal.
        self.tray._bridge._push(Event("endpoint", "start", "choosing an endpoint", ""))
        self.assertTrue(self.pump_until(
            lambda: any(said for _g, _l, said in self.window._checklist.texts())))
        self.window.show()
        APP.processEvents()
        self.assertTrue(any(said for _g, _l, said in self.window._checklist.texts()))

    def test_the_checklist_advances_then_the_statistics_appear(self):
        # A delay per step, so the connect is genuinely in flight while the
        # checklist is read -- which is the case that matters and the one a
        # zero-delay fake cannot show.
        self.build(FakeBackend(delay=0.05, devices=big_fleet()))
        self.tray.request_snapshot()
        self.settle()

        self.window.set_search_text("MACHINE-042")
        APP.processEvents()
        self.window._table.selectRow(0)
        APP.processEvents()
        self.assertTrue(self.window._connect_button.isEnabled())
        self.window._connect_button.click()
        APP.processEvents()

        # Immediately: the click has been submitted and nothing has come back,
        # and the card already says which site was asked for.
        self.assertEqual(self.window._headline.text(), "Connecting to MACHINE-042")
        self.assertTrue(self.window._checklist.isVisible())
        # And the Connect button is not clickable a second time.
        self.assertFalse(self.window._connect_button.isEnabled())

        def some_step_is_done():
            return any(glyph == fleet_module.STEP_GLYPHS[fleet_module.STEP_DONE]
                       for glyph, _label, _said in self.window._checklist.texts())

        self.assertTrue(self.pump_until(some_step_is_done),
                        "the checklist never advanced")
        # The steps carry what they actually said, not just a tick.
        said = [message for _glyph, _label, message in self.window._checklist.texts()]
        self.assertTrue(any(said), "no step reported what it did")

        self.assertTrue(self.pump_until(
            lambda: self.window._headline.text() == "MACHINE-042", timeout=20.0),
            "never reached connected")
        self.settle(rounds=3)
        self.assertTrue(self.window._stats.isVisible())
        self.assertTrue(self.window._facts.isVisible())
        self.assertFalse(self.window._checklist.isVisible())
        self.assertTrue(self.window._disconnect_button.isVisible())
        self.assertEqual(self.backend.status()["state"], State.CONNECTED)

    def test_disconnect_puts_it_back(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.backend.connect("LINE-3")
        self.tray.request_snapshot()
        self.settle()
        self.assertEqual(self.window._headline.text(), "LINE-3")
        self.assertTrue(self.window._disconnect_button.isVisible())

        self.window._disconnect_button.click()
        self.settle(rounds=3)
        self.assertEqual(self.window._headline.text(), "Not connected")
        self.assertFalse(self.window._disconnect_button.isVisible())
        self.assertEqual(self.backend.status()["state"], State.IDLE)

    def test_a_route_conflict_is_amber_and_a_live_tunnel_never_a_failure(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        # DRYER-2 sits on 192.168.1.0/24, which FakeBackend routes by host.
        self.backend.connect("DRYER-2")
        self.tray.request_snapshot()
        self.settle()
        status = self.backend.status()
        self.assertTrue(status["conflict"], "the fake did not produce a conflict")

        from catchfree.desktop import icon as icon_module
        from catchfree.desktop import menu as menu_module
        self.assertEqual(self.window._state, menu_module.DEGRADED)
        amber = icon_module.state_color(menu_module.CONNECTING, self.window._dark).name()
        green = icon_module.state_color(menu_module.CONNECTED, self.window._dark).name()
        self.assertIn(amber, self.window._dot.styleSheet())
        self.assertNotIn(green, self.window._dot.styleSheet())
        # A live tunnel all the same: the facts, the statistics and Disconnect
        # are all there, and the conflict is explained rather than alarmed about.
        self.assertTrue(self.window._conflict.isVisible())
        self.assertIn("192.168.1.0/24", self.window._conflict.text())
        self.assertTrue(self.window._stats.isVisible())
        self.assertTrue(self.window._disconnect_button.isVisible())

    def test_a_refusal_is_shown_in_the_window_not_only_as_a_toast(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.backend.connect("LINE-3")          # a tunnel is already up
        self.tray.request_snapshot()
        self.settle()
        with mock.patch.object(self.tray._tray, "showMessage"):
            self.tray.connect_device(1, "MACHINE-042")
            self.settle(rounds=3)
        self.assertTrue(self.window._error.isVisible())
        self.assertNotEqual(self.window._error.text(), "")

    def test_a_failed_attempt_shows_where_it_stopped(self):
        self.build(FakeBackend(delay=0, fail_at="registered", devices=big_fleet()))
        self.tray.request_snapshot()
        self.settle()
        with mock.patch.object(self.tray._tray, "showMessage"):
            self.tray.connect_device(1, "MACHINE-042")
            self.settle(rounds=3)
        self.assertTrue(self.pump_until(
            lambda: self.window._checklist.isVisible()
            and any(glyph == fleet_module.STEP_GLYPHS[fleet_module.STEP_FAILED]
                    for glyph, _l, _m in self.window._checklist.texts())),
            "the failed step was never marked")
        self.assertEqual(self.backend.status()["state"], State.IDLE)


class GatewayLinkTests(WindowTestCase):
    """The Gateway row opens the Ewon's own web page.

    The Qt-free half -- which addresses become a URL at all -- is
    tests/test_desktop_fleet.py's GatewayUrlTests. What is here is what only
    Qt can answer: that the anchor is really rendered, that the address is
    still readable and selectable, that nothing but a validated address ever
    reaches the rich-text engine, and that the click leaves as an intent
    rather than launching a browser on the desktop of whoever runs this.
    """

    def _gateway_label(self):
        return self.window._facts._rows[fleet_module.GATEWAY_LABEL][1]

    def test_the_gateway_row_opens_the_ewons_own_page(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.backend.connect("MACHINE-042")
        self.tray.request_snapshot()
        self.settle(rounds=3)

        value = self._gateway_label()
        self.assertEqual(value.text(),
                         '<a href="http://10.219.12.30">10.219.12.30</a>')
        self.assertEqual(value.textFormat(), Qt.TextFormat.RichText)
        # The address is still the text of the row, and still selectable, so
        # "paste it into a VNC client" costs nothing for the link's sake.
        flags = value.textInteractionFlags()
        self.assertTrue(flags & Qt.TextInteractionFlag.TextSelectableByMouse)
        self.assertTrue(flags & Qt.TextInteractionFlag.LinksAccessibleByMouse)

        # THE IMPORTANT ONE. Qt must not be the thing that launches a browser:
        # this assertion is what stops this very test from opening one on the
        # desktop of whoever runs the suite.
        self.assertFalse(value.openExternalLinks())

        asked = []
        self.window.device_page_requested.connect(asked.append)
        value.linkActivated.emit("http://10.219.12.30")
        APP.processEvents()
        self.assertEqual(asked, ["http://10.219.12.30"])
        # And end to end: this case builds a real tray, so the same click also
        # came out of the INJECTED opener. Which is the whole point of routing
        # it that way -- with openExternalLinks above, the assertion below
        # would have been a browser window on the desktop of whoever ran this.
        self.assertEqual(self.opened, ["http://10.219.12.30"])

    def test_an_idle_card_has_no_link_left_behind(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.backend.connect("MACHINE-042")
        self.tray.request_snapshot()
        self.settle(rounds=3)
        self.assertEqual(self._gateway_label().textFormat(), Qt.TextFormat.RichText)

        self.backend.disconnect()
        self.tray.request_snapshot()
        self.settle(rounds=3)

        value = self._gateway_label()
        # The row reverts all the way to plain text: a stale anchor pointing at
        # the site you just left is worse than no anchor, and PlainText is what
        # keeps every other value in this card from being read as markup.
        self.assertEqual(value.textFormat(), Qt.TextFormat.PlainText)
        self.assertNotIn("<a", value.text())

    def test_a_gateway_that_is_not_an_address_stays_characters(self):
        # The rich-text engine never sees anything gateway_url() did not vouch
        # for. Driven through set_pairs directly: no backend produces this,
        # and that is exactly why it is worth pinning.
        self.build()
        hostile = {"gateway": "<b>10.0.0.1</b>", "ifname": "tap0",
                   "vpnIp": "10.0.0.9", "routes": [], "conflict": None}
        self.window._facts.set_pairs(fleet_module.connection_rows(hostile),
                                     fleet_module.connection_links(hostile))
        value = self._gateway_label()
        self.assertEqual(value.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(value.text(), "<b>10.0.0.1</b>")


class WindowAndTrayShareStateTests(WindowTestCase):
    def test_the_window_never_touches_the_bridge_itself(self):
        # The rule that keeps the two threads apart: everything the window
        # wants leaves as a signal, and the tray is what submits it to the
        # worker. Parsed rather than grepped -- the module's own header is a
        # long explanation of this rule and says every forbidden word.
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "catchfree", "desktop", "window.py"),
                  "r", encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names.update(alias.name for alias in node.names)
        for forbidden in ("Bridge", "_bridge", "Worker", "_worker", "submit",
                          "connect_device", "disconnect_device"):
            self.assertNotIn(forbidden, names, forbidden)

    def test_both_surfaces_say_the_same_thing_at_the_same_moment(self):
        self.build()
        self.backend.connect("OVEN-12")
        self.tray.request_snapshot()
        self.settle()
        title = self.tray._title.text()
        self.assertEqual(self.window._headline.text(), title)
        self.assertEqual(self.window._detail.text(), self.tray._detail.text())

    def test_a_visible_window_polls_at_the_open_cadence(self):
        self.build(show=False)
        self.assertEqual(self.tray._timer.interval(), tray_module.POLL_CLOSED_MS)
        self.window.show()
        APP.processEvents()
        self.assertEqual(self.tray._timer.interval(), tray_module.POLL_OPEN_MS)
        self.window.hide()
        APP.processEvents()
        self.assertEqual(self.tray._timer.interval(), tray_module.POLL_CLOSED_MS)

    def test_the_menu_offers_the_window_only_once_there_is_one(self):
        bare, _none = tray_module.build(FakeBackend(delay=0), with_window=False)
        self.addCleanup(bare.shutdown)
        labels = [a.text() for a in bare._menu.actions() if a.isVisible()]
        self.assertNotIn("Fleet window", labels)
        self.build()
        labels = [a.text() for a in self.tray._menu.actions() if a.isVisible()]
        self.assertIn("Fleet window", labels)


class ClosingIsNotQuittingTests(WindowTestCase):
    def test_closing_hides_the_window_and_leaves_the_application_running(self):
        self.build()
        quits = []
        self.window.quit_requested.connect(lambda: quits.append(True))
        with mock.patch.object(APP, "quit") as app_quit:
            self.window.close()
            APP.processEvents()
        self.assertFalse(self.window.isVisible())
        self.assertEqual(quits, [], "closing the window asked to quit")
        self.assertFalse(app_quit.called)
        # The tray is still there, and still polling.
        self.assertFalse(self.tray._closed)
        self.tray.request_snapshot()
        self.settle()
        self.assertIsNotNone(self.tray._snapshot)

    def test_it_can_be_raised_again_afterwards(self):
        self.build()
        self.window.close()
        APP.processEvents()
        self.tray._tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
        APP.processEvents()
        self.assertTrue(self.window.isVisible())

    def test_with_no_tray_closing_the_window_does_ask_to_quit(self):
        # Mode 3. There is nothing else on screen, so a window that only hid
        # would leave the process invisible and unkillable from the desktop.
        self.build(hide_on_close=False)
        quits = []
        self.window.quit_requested.connect(lambda: quits.append(True))
        self.window.close()
        APP.processEvents()
        self.assertEqual(quits, [True])

    def test_quit_from_the_window_never_drops_a_tunnel(self):
        # Against a backend whose tunnel belongs to someone else, like the real
        # ServiceBackend's does: a FakeBackend owns its tunnel and legitimately
        # ends it on release, which would hide the bug this guards.
        from tests.test_desktop_tray import DaemonBackend

        backend = DaemonBackend(delay=0, devices=big_fleet())
        self.build(backend)
        backend.connect("LINE-3")
        self.tray.request_snapshot()
        self.settle()
        with mock.patch.object(APP, "quit") as app_quit:
            # The signal both Quit paths use. Not the button: with a tray
            # there is no button, because quitting a panel application is the
            # panel icon's job -- see WhereQuitLivesTests below.
            self.window.quit_requested.emit()
            APP.processEvents()
        self.assertTrue(app_quit.called)
        # DaemonBackend.disconnect and .logout raise AssertionError; getting
        # here at all is the assertion. The tunnel is still up.
        self.assertEqual(backend.released, 1)
        self.assertEqual(backend.status()["state"], State.CONNECTED)


class WhereQuitLivesTests(WindowTestCase):
    """Quit belongs to the tray icon, except when there is no tray icon.

    A Quit button in the window invites someone to end the whole application
    when all they wanted was to put the window away -- and closing already
    does that. The exception is mode 3, Qt running on a session with no
    system tray: there is no icon to quit from, and a window with no way out
    is the "unquittable" state the spec forbids.
    """

    def test_no_quit_button_when_there_is_a_tray(self):
        self.build()
        self.assertIsNone(self.window._quit_button)
        labels = [b.text() for b in self.window.findChildren(window_module.QPushButton)]
        self.assertNotIn("Quit", labels)

    def test_a_quit_button_when_there_is_no_tray(self):
        window = window_module.FleetWindow(steps=SESSION_STEPS, hide_on_close=False)
        self.addCleanup(window.deleteLater)
        labels = [b.text() for b in window.findChildren(window_module.QPushButton)]
        self.assertIn("Quit", labels, "mode 3 would leave the app unquittable")

    def test_the_two_conditions_cannot_drift_apart(self):
        # The button's presence and "closing quits" are the same question --
        # is this window the only surface? -- so they read the same flag.
        window = window_module.FleetWindow(steps=SESSION_STEPS, hide_on_close=False)
        self.addCleanup(window.deleteLater)
        self.assertIsNotNone(window._quit_button)
        self.assertFalse(window._hide_on_close)


class RecentDevicesArePersistedTests(WindowTestCase):
    def test_a_connect_is_remembered_across_a_restart(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.tray.connect_device(4, "OVEN-12")
        self.settle(rounds=3)
        self.assertIn("4", self.tray._recent)

        # A whole new front end over a new backend, same settings file.
        again, _window = tray_module.build(FakeBackend(delay=0, devices=big_fleet()),
                                           account="acme", user="ann",
                                           password="secret", with_window=False)
        self.addCleanup(again.shutdown)
        self.assertEqual(again._recent[:1], ["4"])
        again.request_snapshot()
        self.assertTrue(again._worker.wait_idle(20.0))
        APP.processEvents()
        offered = [a.text() for a in again._recent_actions if a.isVisible()]
        self.assertEqual(offered[0], "OVEN-12")

    def test_the_list_stays_short_and_most_recent_first(self):
        self.build()
        for device_id in range(1, 20):
            self.tray._remember(device_id)
        self.settle(rounds=2)
        self.assertEqual(len(self.tray._recent), fleet_module.RECENT_MEMORY)
        self.assertEqual(self.tray._recent[0], "19")

    def test_nothing_but_device_ids_reaches_the_settings_file(self):
        self.build()
        self.tray.connect_device(3, "LINE-3")
        self.settle(rounds=3)
        settings = self.tray._bridge.get_settings()["settings"]
        self.assertEqual(settings["recentDevices"], "3")
        for value in settings.values():
            self.assertNotIn("secret", str(value))
            self.assertNotIn("ann", str(value))


class ItLooksLikeAKdeApplicationTests(WindowTestCase):
    def test_there_is_no_stylesheet_anywhere_but_on_the_state_markers(self):
        # setStyleSheet is allowed for exactly one thing: the colour of a dot
        # or a checklist marker, which comes from the shared state palette.
        # Anything else would be restyling Qt to look like the web UI.
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "catchfree", "desktop", "window.py"),
                  "r", encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        calls = [node for node in ast.walk(tree)
                 if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute)
                 and node.func.attr == "setStyleSheet"]
        self.assertTrue(calls, "the state markers stopped being coloured at all")
        for call in calls:
            # `"color: %s;" % <something>(...).name()`, and nothing else: one
            # CSS property, and a value that is a QColor from somewhere else.
            argument = call.args[0]
            self.assertIsInstance(argument, ast.BinOp, ast.dump(argument))
            self.assertEqual(argument.left.value, "color: %s;")
            source = ast.dump(argument.right)
            # Either the shared palette directly, or _step_colour, which is
            # nothing but a mapping onto it.
            self.assertTrue("state_color" in source or "_step_colour" in source,
                            source)

    def test_the_state_colours_are_the_shared_palette_not_a_new_one(self):
        from catchfree.desktop import icon as icon_module
        from catchfree.desktop import menu as menu_module
        for state in menu_module.TRAY_STATES:
            self.assertIn(state, icon_module.DARK)
            self.assertIn(state, icon_module.LIGHT)

    def test_the_window_grabs_to_a_picture_of_the_fleet(self):
        # The offscreen platform still renders; grab() is how this window gets
        # looked at without opening one on the person's desktop.
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window.resize(1280, 820)
        APP.processEvents()
        pixmap = self.window.grab()
        self.assertFalse(pixmap.isNull())
        self.assertEqual(pixmap.width(), 1280)
        directory = tempfile.mkdtemp(prefix="catchfree-shot-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "fleet.png")
        self.assertTrue(pixmap.save(path))
        self.assertGreater(os.path.getsize(path), 1000)


if __name__ == "__main__":
    unittest.main()


class StatusDotTests(WindowTestCase):
    """The fleet table draws the same dot the web UI draws.

    One palette, one set of shapes, two front ends: green means the same
    thing in both, and offline draws nothing in both. A device status that
    rendered one way in a browser and another way in a window would be two
    things to learn for one fact.
    """

    ALL_STATUSES = ("online", "offline", "waking", "approval",
                    "disabled", "unknown")

    def rows_of_every_status(self):
        rows = []
        for index, status in enumerate(self.ALL_STATUSES):
            rows.append({
                "id": index, "name": "DEV-%d" % index, "sn": "1904-000%d" % index,
                "description": "", "lanIp": "10.0.0.1",
                "subnetMask": "255.255.255.0", "vpnIp": None, "status": status,
                "lastSeen": None, "connectedUsers": [], "firmware": None,
                "firmwareStatus": {"status": None, "statusText": None,
                                   "securityUpgradeAvailable": None},
            })
        return rows

    def model_of_every_status(self):
        model = model_module.FleetModel()
        model.set_rows(self.rows_of_every_status())
        return model

    def decoration(self, model, row):
        return model.data(model.index(row, fleet_module.COL_STATUS),
                          Qt.ItemDataRole.DecorationRole)

    def test_online_has_a_dot(self):
        model = self.model_of_every_status()
        self.assertIsNotNone(self.decoration(model, 0))

    def test_offline_has_none(self):
        # None, not a transparent pixmap: Qt then reserves no space for a
        # decoration at all, which is what "draws nothing" has to mean.
        model = self.model_of_every_status()
        self.assertIsNone(self.decoration(model, 1))

    def test_every_other_status_keeps_a_mark(self):
        # Once the two common cases are green and blank, anything at all in
        # that column means look closer -- so the rare states must not also
        # be blank.
        model = self.model_of_every_status()
        for row in range(2, len(self.ALL_STATUSES)):
            self.assertIsNotNone(self.decoration(model, row),
                                 "%s lost its mark" % self.ALL_STATUSES[row])

    def test_the_word_is_still_there_for_a_screen_reader(self):
        # The dot is not the only carrier of the status, which is what made
        # the web UI's identical-grey-rings collapse a real defect.
        model = self.model_of_every_status()
        for row in range(len(self.ALL_STATUSES)):
            word = model.data(model.index(row, fleet_module.COL_STATUS),
                              Qt.ItemDataRole.DisplayRole)
            self.assertTrue(word and word.strip())

    def test_one_icon_per_status_not_one_per_row(self):
        # 280 rows, six statuses: painting per row would be 280 pixmaps for
        # six distinct pictures.
        model = self.model_of_every_status()
        first = self.decoration(model, 0)
        model.set_rows(self.rows_of_every_status())
        self.assertIs(self.decoration(model, 0), first)


# -- history and logs ------------------------------------------------------
#
# The Qt-free half of this -- newest first, the three outcomes, the two
# sources, what a line says -- is tests/test_desktop_logs.py. What is here is
# what only Qt can answer: that selecting a row fetches once rather than 280
# times, that markup in a line comes out as characters, and that a refused log
# leaves everything else on screen alone.

class LogBackend(FakeBackend):
    """A FakeBackend whose device_log can be counted, faulted, or scripted.

    Counting is the point of most of it: "arrowing down a 280-row table must
    not become 280 daemon RPCs" is not a thing you can see in a screenshot.
    """

    def __init__(self, *args, **kwargs):
        FakeBackend.__init__(self, *args, **kwargs)
        # Appended from the tray's worker thread and read from the test's;
        # list.append is atomic, and every read here happens after a settle().
        self.log_calls = []
        self.log_fault = None
        self.log_lines = None
        self.log_gate = None

    def device_log(self, device_id, limit=50):
        self.log_calls.append(device_id)
        if self.log_gate is not None:
            self.log_gate.wait(10.0)
        if self.log_fault is not None:
            raise Talk2MError(self.log_fault,
                              fault=Fault(None, "AccessDenied", self.log_fault,
                                          "ask an account administrator", ""))
        if self.log_lines is not None:
            return log_block(device_id, {"lines": list(self.log_lines), "code": 0,
                                         "message": "", "startIndex": "0",
                                         "endIndex": str(len(self.log_lines))})
        return FakeBackend.device_log(self, device_id, limit=limit)


class LogPaneTestCase(WindowTestCase):
    """A window over a LogBackend, with the fleet already loaded."""

    def build_logs(self, devices=None, **kwargs):
        backend = LogBackend(delay=0,
                             devices=devices if devices is not None else big_fleet())
        tray, window = self.build(backend, **kwargs)
        self.tray.request_snapshot()
        self.settle()
        return tray, window

    def select_device(self, device_id):
        """Put the cursor on one device, wherever the current sort put it."""
        row = self.window._proxy.proxy_row_of(device_id)
        self.assertGreaterEqual(row, 0, "device %r is not in the view" % (device_id,))
        self.window._table.selectRow(row)
        APP.processEvents()

    def wait_for_log(self, timeout=10.0):
        self.assertTrue(
            self.pump_until(
                lambda: self.window._logs.outcome() not in (
                    logs_module.DEVICE_LOG_LOADING, logs_module.DEVICE_LOG_NONE),
                timeout=timeout),
            "the history pane never left its loading state")


class DeviceLogFetchTests(LogPaneTestCase):
    def test_selecting_a_row_fetches_that_devices_log_once_and_shows_it(self):
        self.build_logs()
        self.select_device(1)
        self.wait_for_log()
        self.settle()
        self.assertEqual(self.backend.log_calls, [1])
        self.assertEqual(self.window._logs.outcome(), logs_module.DEVICE_LOG_OK)
        text = self.window._logs.history_text()
        # Every canned line for MACHINE-042, decoded, and the newest one first.
        for line in FAKE_DEVICE_LOG[1]:
            self.assertIn(line.split(":")[-1][:40], text)
        self.assertTrue(text.startswith(FAKE_DEVICE_LOG[1][-1]),
                        "the pane did not open on the most recent entry")
        # And the pane says which of 280 sites this is.
        self.assertEqual(self.window._logs._subject.text(), "MACHINE-042")

    def test_a_second_row_is_one_more_call_and_never_the_whole_fleet(self):
        self.build_logs()
        self.select_device(1)
        self.wait_for_log()
        self.settle()
        self.select_device(2)
        self.wait_for_log()
        self.settle()
        self.assertEqual(self.backend.log_calls, [1, 2])
        self.assertEqual(self.window._logs.device_id(), 2)

    def test_a_poll_that_re_renders_the_fleet_asks_for_nothing(self):
        # render() -> _on_selection() runs once a second while the window is
        # open. A fetch from there would be an RPC per second, forever.
        self.build_logs()
        self.select_device(1)
        self.wait_for_log()
        self.settle()
        for _ in range(5):
            self.window.update_state(dict(self.tray._snapshot))
            APP.processEvents()
        self.settle()
        self.assertEqual(self.backend.log_calls, [1])

    def test_arrowing_across_sixty_rows_issues_one_fetch_for_the_row_it_stopped_on(self):
        self.build_logs()
        self.window._table.sortByColumn(fleet_module.COL_NAME,
                                        Qt.SortOrder.AscendingOrder)
        APP.processEvents()
        # No event loop between them, which is what a held arrow key looks
        # like: selectionChanged is emitted directly, so _on_selection runs
        # sixty times and the debounce timer is restarted sixty times.
        start = time.perf_counter()
        for row in range(60):
            self.window._table.selectRow(row)
        elapsed = time.perf_counter() - start
        self.assertEqual(self.backend.log_calls, [],
                         "a fetch went out before the selection settled")
        self.wait_for_log()
        self.settle()
        self.assertEqual(len(self.backend.log_calls), 1,
                         "sixty rows became %d fetches" % len(self.backend.log_calls))
        self.assertEqual(self.backend.log_calls[0], self.window._proxy.device_id_at(59))
        # Not a benchmark with a number to beat -- a guard against the shape of
        # the cost changing. Sixty selection changes are sixty renders of a
        # status line and one timer restart each; if one of them ever grows a
        # round trip, this stops being milliseconds.
        self.assertLess(elapsed, 1.0,
                        "sixty selection changes took %.0f ms" % (elapsed * 1000))

    def test_nothing_is_fetched_while_the_panel_is_closed(self):
        self.build_logs()
        self.window._logs_button.setChecked(False)
        APP.processEvents()
        self.select_device(1)
        self.select_device(2)
        self.assertFalse(self.pump_until(lambda: bool(self.backend.log_calls),
                                        timeout=1.0),
                         "a hidden pane asked the daemon for a log")
        # And opening it asks for the row that was selected all along.
        self.window._logs_button.setChecked(True)
        APP.processEvents()
        self.wait_for_log()
        self.settle()
        self.assertEqual(self.backend.log_calls, [2])

    def test_nothing_is_fetched_while_the_session_log_is_the_tab_on_screen(self):
        self.build_logs()
        self.window._logs.show_tab(logpane_module.SESSION_TAB)
        APP.processEvents()
        self.select_device(1)
        self.assertFalse(self.pump_until(lambda: bool(self.backend.log_calls),
                                        timeout=1.0))
        self.window._logs.show_tab(logpane_module.HISTORY_TAB)
        APP.processEvents()
        self.wait_for_log()
        self.settle()
        self.assertEqual(self.backend.log_calls, [1])
        # Back and forth costs nothing more: the device was already asked for.
        self.window._logs.show_tab(logpane_module.SESSION_TAB)
        self.window._logs.show_tab(logpane_module.HISTORY_TAB)
        self.settle()
        self.assertEqual(self.backend.log_calls, [1])

    def test_an_answer_for_a_row_nobody_is_on_any_more_is_dropped(self):
        self.build_logs()
        self.select_device(1)
        self.wait_for_log()
        self.settle()
        before = self.window._logs.history_text()
        stale = {"ok": True, "result": log_block(
            999, {"lines": ["2020-01-01T00:00:00 STALE:DEV999:from another site"],
                  "code": 0, "message": "", "startIndex": "0", "endIndex": "1"})}
        self.assertFalse(self.window.apply_device_log(999, stale))
        self.assertEqual(self.window._logs.history_text(), before)
        self.assertNotIn("STALE", self.window._logs.history_text())

    def test_the_device_id_survives_the_round_trip_through_the_worker(self):
        # It has to: a refusal comes back as an error envelope with no deviceId
        # in it, so the tag is the only thing that says which site it was for.
        self.build_logs()
        seen = []
        self.window.apply_device_log = lambda device_id, result: seen.append(device_id)
        self.tray.request_device_log(4)
        self.settle()
        self.assertEqual([str(value) for value in seen], ["4"])


class DeviceLogOutcomesOnScreenTests(LogPaneTestCase):
    """Entries, no entries, and a refusal, and they must not look alike."""

    def test_entries(self):
        self.build_logs()
        self.select_device(1)
        self.wait_for_log()
        self.assertEqual(self.window._logs.outcome(), logs_module.DEVICE_LOG_OK)
        self.assertTrue(self.window._logs._history.isVisible())
        self.assertFalse(self.window._logs._history_filler.isVisible())
        self.assertNotEqual(self.window._logs.history_text(), "")
        self.assertEqual(self.window._logs.history_note(), "")

    def test_no_entries(self):
        self.build_logs()
        self.select_device(5)           # canned, and with no logbook of its own
        self.wait_for_log()
        self.assertEqual(self.window._logs.outcome(), logs_module.DEVICE_LOG_EMPTY)
        self.assertFalse(self.window._logs._history.isVisible())
        self.assertEqual(self.window._logs.history_note(),
                         logs_module.DEVICE_LOG_EMPTY_TEXT)
        # And the sentence sits under the site name rather than floating in
        # the middle of a blank pane -- see the filler's own comment.
        self.assertTrue(self.window._logs._history_filler.isVisible())

    def test_a_refusal(self):
        self.build_logs()
        self.backend.log_fault = "You are not allowed to read this device's log."
        self.select_device(1)
        self.wait_for_log()
        self.assertEqual(self.window._logs.outcome(), logs_module.DEVICE_LOG_REFUSED)
        self.assertFalse(self.window._logs._history.isVisible())
        note = self.window._logs.history_note()
        self.assertIn("not allowed", note)
        self.assertIn("ask an account administrator", note)

    def test_the_three_are_told_apart_by_words_and_not_only_by_colour(self):
        from catchfree.desktop import icon as icon_module
        from catchfree.desktop import menu as menu_module
        self.build_logs()
        seen = {}
        self.select_device(1)
        self.wait_for_log()
        seen["ok"] = (self.window._logs.outcome(), self.window._logs.history_note())
        self.select_device(5)
        self.wait_for_log()
        seen["empty"] = (self.window._logs.outcome(), self.window._logs.history_note())
        empty_colour = self.window._logs._history_note.palette().windowText().color().name()
        self.backend.log_fault = "Access denied."
        self.select_device(1)
        self.assertTrue(self.pump_until(
            lambda: self.window._logs.outcome() == logs_module.DEVICE_LOG_REFUSED))
        seen["refused"] = (self.window._logs.outcome(), self.window._logs.history_note())
        refused_colour = self.window._logs._history_note.palette().windowText().color().name()

        outcomes = [outcome for outcome, _note in seen.values()]
        self.assertEqual(len(set(outcomes)), 3, seen)
        notes = [note for _outcome, note in seen.values()]
        self.assertEqual(len(set(notes)), 3, seen)
        # Colour on top of the words, never instead of them, and out of the
        # shared state palette rather than a new one.
        self.assertNotEqual(refused_colour, empty_colour)
        self.assertEqual(
            refused_colour,
            icon_module.state_color(menu_module.FAILED, self.window._dark).name())

    def test_a_refusal_leaves_the_table_the_card_and_the_tunnel_alone(self):
        self.build_logs()
        self.backend.connect("LINE-3")
        self.tray.request_snapshot()
        self.settle()
        headline = self.window._headline.text()
        rows = self.window._model.rowCount()
        self.assertEqual(headline, "LINE-3")

        self.backend.log_fault = "Access denied."
        self.select_device(1)
        self.assertTrue(self.pump_until(
            lambda: self.window._logs.outcome() == logs_module.DEVICE_LOG_REFUSED))
        self.settle()
        self.assertEqual(self.window._headline.text(), headline)
        self.assertEqual(self.window._model.rowCount(), rows)
        self.assertEqual(self.window._selected_id, 1)
        self.assertFalse(self.window._error.isVisible(),
                         "a refused log was reported as a failed action")
        self.assertTrue(self.window._disconnect_button.isVisible())
        self.assertEqual(self.backend.status()["state"], State.CONNECTED)


class LogLinesAreCharactersTests(LogPaneTestCase):
    """A log line is free text written by other people and by Talk2M.

    Qt's AutoText hands a string that "might be rich text" to the HTML engine
    on its own, so this is the Qt analogue of the innerHTML rule the browser
    UI holds -- and tests/js/markup.test.js already feeds that one the same
    hostile line.
    """

    HOSTILE = ("2026-08-19T07:41:02 USERLOG:DEV1:USR77:LOG><script>window.pwned = "
               "true;</script><b>bold</b><img src=x onerror=\"pwned()\">")

    def test_markup_in_a_log_line_renders_as_the_characters_it_is(self):
        self.build_logs()
        self.backend.log_lines = [self.HOSTILE]
        self.select_device(1)
        self.wait_for_log()
        text = self.window._logs.history_text()
        self.assertIn("<script>window.pwned = true;</script>", text)
        self.assertIn("<b>bold</b>", text)
        self.assertIn("<img src=x onerror=\"pwned()\">", text)

    def test_a_device_name_full_of_markup_stays_a_name(self):
        devices = [dict(device) for device in FAKE_DEVICES]
        devices[0] = dict(devices[0], name="<b>MACHINE</b>-042")
        self.build_logs(devices=devices)
        self.select_device(1)
        APP.processEvents()
        self.assertEqual(self.window._logs._subject.text(), "<b>MACHINE</b>-042")
        self.assertEqual(self.window._headline.text(), "Not connected")

    def test_every_label_that_carries_someone_elses_text_is_plain(self):
        # The flag, not the rendering: PlainText is what turns Qt's guessing
        # off for good, and a label that lost it would only misbehave for the
        # one string that happens to look like markup.
        self.build_logs()
        panel = self.window._logs
        for label in (panel._subject, panel._history_note, panel._session_note,
                      self.window._headline, self.window._detail,
                      self.window._status, self.window._error,
                      self.window._conflict):
            self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText,
                             label.objectName() or label.text())

    def test_no_markup_path_exists_anywhere_in_the_desktop_package(self):
        # setHtml/insertHtml/appendHtml are the three ways a QTextDocument can
        # be handed markup. None of them appears; the panes are built with
        # QTextCursor.insertText, which inserts characters.
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        package = os.path.join(root, "catchfree", "desktop")
        offenders = []
        for name in sorted(os.listdir(package)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(package, name), "r", encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr in (
                        "setHtml", "insertHtml", "appendHtml", "toHtml"):
                    offenders.append("%s:%s" % (name, node.attr))
        self.assertEqual(offenders, [])

    def test_the_log_pane_has_no_stylesheet_either(self):
        # window.py's rule, for window.py's reason: the point of a native front
        # end is that it is not the web UI in a different box. The one thing
        # here that carries state goes through a QPalette instead.
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "catchfree", "desktop", "logpane.py"),
                  "r", encoding="utf-8") as handle:
            tree = ast.parse(handle.read())
        calls = [node for node in ast.walk(tree)
                 if isinstance(node, ast.Attribute) and node.attr == "setStyleSheet"]
        self.assertEqual(calls, [])


class SessionLogTests(LogPaneTestCase):
    def show_session(self):
        self.window._logs.show_tab(logpane_module.SESSION_TAB)
        APP.processEvents()

    def push_openvpn_line(self, text="TUN/TAP device tap0 opened"):
        """Exactly what the daemon forwards from openvpn's stdout, through the
        real Bridge pump and the real queued signal."""
        self.tray._bridge._push(Event("log", "ok", text, ""))
        self.assertTrue(self.pump_until(
            lambda: any(event.get("message") == text
                        for event in self.window._events)),
            "the openvpn line never reached the window")

    def test_it_shows_the_connect_steps_and_openvpns_own_lines(self):
        self.build_logs()
        self.tray.connect_device(1, "MACHINE-042")
        self.settle(rounds=3)
        self.push_openvpn_line()
        self.show_session()
        text = self.window._logs.session_text()
        self.assertIn("endpoint", text)
        self.assertIn("TUN/TAP device tap0 opened", text)
        # Newest first: the line that just arrived is the one already on screen.
        self.assertTrue(text.startswith("TUN/TAP device tap0 opened"), text[:120])

    def test_each_filter_selects_the_right_subset(self):
        self.build_logs()
        self.tray.connect_device(1, "MACHINE-042")
        self.settle(rounds=3)
        self.push_openvpn_line()
        self.show_session()
        panel = self.window._logs

        panel.select_source(logs_module.SOURCE_ALL)
        every = panel.session_text().splitlines()
        panel.select_source(logs_module.SOURCE_SESSION)
        session = panel.session_text().splitlines()
        panel.select_source(logs_module.SOURCE_OPENVPN)
        openvpn = panel.session_text().splitlines()

        self.assertEqual(openvpn, ["TUN/TAP device tap0 opened"])
        self.assertNotIn("TUN/TAP device tap0 opened", session)
        self.assertTrue(any(line.startswith("endpoint") for line in session))
        self.assertEqual(len(session) + len(openvpn), len(every))
        panel.select_source(logs_module.SOURCE_ALL)
        self.assertEqual(panel.session_text().splitlines(), every)

    def test_an_empty_filter_says_which_kind_of_empty_it_is(self):
        self.build_logs()
        self.show_session()
        panel = self.window._logs
        self.assertEqual(panel.session_note(), logs_module.SESSION_LOG_EMPTY_TEXT)
        self.tray.connect_device(1, "MACHINE-042")
        self.settle(rounds=3)
        self.assertTrue(self.pump_until(lambda: panel.session_text() != ""))
        panel.select_source(logs_module.SOURCE_OPENVPN)
        self.assertEqual(panel.session_note(), logs_module.SESSION_LOG_FILTERED_TEXT)

    def test_a_window_built_after_the_connect_still_has_the_backlog(self):
        # Bridge.logs() replays what this client already did into a window that
        # did not exist at the time. Without it the pane would be blank until
        # the next thing happened -- for a tunnel up since morning, all day.
        backend = LogBackend(delay=0, devices=big_fleet())
        backend.login("acme", "ann", "secret")
        backend.connect("MACHINE-042")
        self.build(backend)
        self.settle(rounds=2)
        self.show_session()
        text = self.window._logs.session_text()
        self.assertIn("endpoint", text)
        self.assertIn("route", text)

    def test_the_pane_is_not_rebuilt_while_nobody_is_reading_it(self):
        # It is fed from openvpn's stdout, which writes about ten lines a
        # second. Rebuilding a document per line for a tab that is not on
        # screen is work nobody asked for.
        self.build_logs()
        panel = self.window._logs
        panel.show_tab(logpane_module.HISTORY_TAB)
        APP.processEvents()
        rebuilds = []
        original = panel._render_session
        panel._render_session = lambda: (rebuilds.append(True), original())[1]
        for index in range(50):
            self.tray._bridge._push(Event("log", "ok", "line %d" % index, ""))
        self.assertTrue(self.pump_until(
            lambda: any(event.get("message") == "line 49"
                        for event in self.window._events)))
        self.assertEqual(rebuilds, [])
        self.show_session()
        self.assertEqual(len(rebuilds), 1)
        self.assertIn("line 49", panel.session_text())


class LogPaneLayoutTests(LogPaneTestCase):
    def test_the_table_keeps_the_height_and_the_log_keeps_its_own(self):
        self.build_logs()
        self.window.resize(1180, 760)
        APP.processEvents()
        table, panel = self.window._splitter.sizes()
        self.assertEqual(panel, window_module.LOG_PANEL_HEIGHT)
        self.assertGreater(table, panel, "the log pane outgrew the fleet table")
        # A taller window is more fleet, not a taller log.
        self.window.resize(1180, 1000)
        APP.processEvents()
        taller, panel_again = self.window._splitter.sizes()
        self.assertGreater(taller, table)
        self.assertEqual(panel_again, window_module.LOG_PANEL_HEIGHT)

    def test_neither_half_can_be_dragged_shut(self):
        # One switch, one answer: the Logs button hides the panel and the
        # splitter only ever resizes it, so the two cannot disagree.
        self.build_logs()
        self.assertFalse(self.window._splitter.childrenCollapsible())

    def test_the_button_and_ctrl_l_are_the_same_switch(self):
        self.build_logs()
        self.assertTrue(self.window._logs_button.isChecked())
        self.window._logs_button.setChecked(False)
        APP.processEvents()
        self.assertFalse(self.window._logs.isVisible())
        self.assertFalse(self.window._logs_shown)
        shortcut = next(action for action in self.window.actions()
                        if action.text() == "Show logs")
        shortcut.trigger()
        APP.processEvents()
        self.assertTrue(self.window._logs_button.isChecked())
        self.assertTrue(self.window._logs.isVisible())

    def test_closing_the_panel_gives_the_window_its_old_minimum_back(self):
        # The window has to stay usable at its minimum size, and a pane nobody
        # wants must not be a floor under how small the window can get.
        self.build_logs()
        with_logs = self.window.minimumSizeHint().height()
        self.window._logs_button.setChecked(False)
        APP.processEvents()
        without = self.window.minimumSizeHint().height()
        self.assertLess(without, with_logs)

    def test_a_customer_with_a_very_long_site_name_cannot_widen_the_minimum(self):
        # A QLabel with word wrap off reports its whole text as its minimum
        # width. One sixty-character site name would otherwise be a floor under
        # how narrow this window can be made, forever.
        self.build_logs()
        before = self.window.minimumSizeHint()
        self.window._logs.set_device(1, "Boulangerie Lambert, four a sole, "
                                        "hall nord, ligne 4, atelier B" * 3)
        APP.processEvents()
        self.assertEqual(self.window.minimumSizeHint(), before)

    def test_it_is_still_usable_at_the_windows_minimum_size(self):
        self.build_logs()
        self.select_device(1)
        self.wait_for_log()
        self.window.resize(self.window.minimumSizeHint())
        APP.processEvents()
        # Every part of it is still on screen and still says something.
        self.assertTrue(self.window._logs._history.isVisible())
        self.assertTrue(self.window._table.isVisible())
        self.assertTrue(self.window._connect_button.isVisible())
        self.assertGreater(self.window._splitter.sizes()[0], 0)
        self.assertGreater(self.window._logs._history.height(), 0)

    def test_the_window_grabs_to_a_picture_with_the_log_in_it(self):
        self.build_logs()
        self.select_device(1)
        self.wait_for_log()
        self.window.resize(1180, 760)
        APP.processEvents()
        pixmap = self.window.grab()
        self.assertFalse(pixmap.isNull())
        directory = tempfile.mkdtemp(prefix="catchfree-logshot-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "logs.png")
        self.assertTrue(pixmap.save(path))
        self.assertGreater(os.path.getsize(path), 1000)


class SessionLogKeepsTheReadersPlaceTests(WindowTestCase):
    """New lines must not yank the view from someone reading scrollback.

    This pane re-renders on every event, which during a connect is about ten
    times a second while openvpn talks -- the one time anyone actually reads
    it. It used to jump to the top on each render, so scrolling back to an
    earlier line lasted about a tenth of a second. The browser pane settled
    the rule already: follow the newest only for someone already there.

    Anchored on the BOTTOM, because the newest line is first here: an arriving
    line is prepended and shifts every absolute position above it, while the
    distance to the end does not move.
    """

    def open_session_log(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.window._on_logs_toggled(True)
        pane = self.window._logs
        pane._tabs.setCurrentIndex(1)
        return pane

    def push(self, count, first=0):
        for index in range(first, first + count):
            self.tray._bridge._push(
                Event("log", "", "openvpn line %d" % index, ""))
        self.pump_until(lambda: True, timeout=0.4)
        APP.processEvents()

    def test_a_reader_scrolled_back_stays_where_they_were(self):
        pane = self.open_session_log()
        self.push(80)
        bar = pane._session.verticalScrollBar()
        bar.setValue(bar.maximum())                 # scrolled to the oldest
        from_end = bar.maximum() - bar.value()
        self.push(40, first=80)
        self.assertEqual(bar.maximum() - bar.value(), from_end,
                         "new lines moved the reader")

    def test_someone_at_the_newest_end_keeps_following(self):
        pane = self.open_session_log()
        self.push(80)
        bar = pane._session.verticalScrollBar()
        bar.setValue(0)                             # newest is the top here
        self.push(40, first=80)
        self.assertEqual(bar.value(), 0, "stopped following the newest")

    def test_a_reader_part_way_up_is_not_dragged_to_either_end(self):
        pane = self.open_session_log()
        self.push(120)
        bar = pane._session.verticalScrollBar()
        bar.setValue(bar.maximum() // 2)
        from_end = bar.maximum() - bar.value()
        self.push(30, first=120)
        self.assertEqual(bar.maximum() - bar.value(), from_end)
        self.assertNotEqual(bar.value(), 0)


class TrafficGraphTests(WindowTestCase):
    """The two sparklines on the connection card, painted for real.

    The decisions behind them -- what is held, what a gap is, where the axis
    stops, what the peak reads as -- are tests/test_desktop_fleet.py's, and
    need no display. What is here is what only Qt can answer: that a poll and
    only a poll puts a sample in, that a hidden window and an idle session put
    nothing in at all, that the line reaches the screen in greyscale, and that
    one second of history costs two small repaints rather than a whole window.
    """

    def connected(self, device="LINE-3"):
        """A shown window with a live tunnel, through the real worker."""
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.backend.connect(device)
        self.tray.request_snapshot()
        self.settle()
        self.assertEqual(self.window._headline.text(), device)
        return self.window

    def graph_module(self):
        from catchfree.desktop import graph as module
        return module

    def feed(self, rates, tx=None, start=0.0, step=1.0):
        """Drive push_stats -- the real path -- with a series of rates.

        Timestamps are injected rather than waited for: a minute of history
        takes a minute, and the buffer's own clock is what `now` overrides.
        The buffer is emptied first, because the connect above already put a
        real-clock sample or two in it.
        """
        self.window._graph.history().clear()
        base = dict(self.tray._snapshot)
        for index, value in enumerate(rates):
            snapshot = dict(base)
            reading = dict(base.get("stats") or {})
            reading["rxRate"] = value
            reading["txRate"] = value if tx is None else tx[index]
            snapshot["stats"] = reading
            self.window.push_stats(snapshot, now=start + index * step)
        APP.processEvents()

    def counter_on(self, widget):
        """-> an object counting paint events delivered to `widget`."""
        from PyQt6.QtCore import QEvent, QObject

        class Counter(QObject):
            def __init__(self):
                QObject.__init__(self)
                self.paints = 0

            def eventFilter(self, _obj, event):
                if event.type() == QEvent.Type.Paint:
                    self.paints += 1
                return False

        counter = Counter()
        widget.installEventFilter(counter)
        self.addCleanup(widget.removeEventFilter, counter)
        return counter

    # -- when it exists at all

    def test_it_appears_with_the_tunnel_and_leaves_with_it(self):
        window = self.connected()
        self.assertTrue(window._graph.isVisible())
        window._disconnect_button.click()
        self.settle(rounds=3)
        self.assertFalse(window._graph.isVisible())
        self.assertEqual(len(window._graph.history()), 0)

    def test_an_idle_session_records_nothing_and_paints_nothing(self):
        self.build()
        counter = self.counter_on(
            self.window._graph._sparks[self.graph_module().RX])
        self.tray.request_snapshot()
        self.settle()
        for _ in range(5):
            self.window.update_state(self.tray._snapshot)
        APP.processEvents()
        self.assertFalse(self.window._graph.isVisible())
        self.assertEqual(len(self.window._graph.history()), 0)
        self.assertEqual(counter.paints, 0)

    def test_a_reconnect_never_inherits_the_last_tunnels_shape(self):
        window = self.connected()
        self.feed([1000.0, 900000.0, 2000.0])
        self.assertGreater(len(window._graph.history()), 0)
        window._disconnect_button.click()
        self.settle(rounds=3)
        self.assertEqual(len(window._graph.history()), 0)
        self.backend.connect("MACHINE-042")
        self.tray.request_snapshot()
        self.settle(rounds=3)
        self.assertEqual(window._headline.text(), "MACHINE-042")
        # Whatever is in there now came from this connection and nothing else.
        self.assertLessEqual(len(window._graph.history()), 2)
        peak = window._graph._peaks[self.graph_module().RX].text()
        self.assertNotIn("878.9 KiB/s", peak)

    # -- one sample per POLL, and only while someone is looking

    def test_a_poll_records_one_sample_and_sixty_events_record_none(self):
        window = self.connected()
        before = len(window._graph.history())
        self.tray.request_snapshot()
        self.settle()
        self.assertEqual(len(window._graph.history()), before + 1)
        held = len(window._graph.history())
        for index in range(60):
            window.push_event({"step": "log", "status": "info",
                               "message": "openvpn line %d" % index})
            window.update_state(self.tray._snapshot)
        APP.processEvents()
        self.assertEqual(len(window._graph.history()), held)

    def test_a_window_nobody_can_see_records_nothing(self):
        window = self.connected()
        window.hide()
        APP.processEvents()
        before = len(window._graph.history())
        self.tray.request_snapshot()
        self.settle()
        self.assertEqual(len(window._graph.history()), before)
        window.show()
        APP.processEvents()
        self.tray.request_snapshot()
        self.settle()
        self.assertEqual(len(window._graph.history()), before + 1)

    # -- what reaches the screen

    def test_the_peak_label_is_the_top_of_the_line_that_is_drawn(self):
        graph = self.graph_module()
        window = self.connected()
        self.feed([1000.0, 512000.0, 2000.0])
        self.assertEqual(window._graph._peaks[graph.RX].text(),
                         "peak 500.0 KiB/s")
        heights = [y for segment in window._graph._sparks[graph.RX].segments()
                   for _x, y in segment]
        self.assertEqual(max(heights), 1.0)
        self.assertIn("500.0 KiB/s",
                      window._graph._sparks[graph.RX].accessibleName())

    def test_an_unmeasured_rate_reaches_the_widget_as_a_break(self):
        graph = self.graph_module()
        window = self.connected()
        # The first sample after a connect has no rate at all, then a reading,
        # then two polls that could not be taken, then a run.
        self.feed([None, 1000.0, None, None, 1500.0, 1600.0, 1700.0])
        segments = window._graph._sparks[graph.RX].segments()
        self.assertEqual([len(segment) for segment in segments], [1, 3])
        for segment in segments:
            for _x, y in segment:
                self.assertNotEqual(y, 0.0)

    def test_the_line_is_greyscale_and_never_a_state_colour(self):
        from catchfree.desktop import icon as icon_module
        graph = self.graph_module()
        window = self.connected()
        self.feed([1000.0 + 40000.0 * (index % 7) for index in range(40)])
        spark = window._graph._sparks[graph.RX]
        APP.processEvents()
        image = spark.grab().toImage()
        self.assertFalse(image.isNull())
        seen = set()
        for y in range(image.height()):
            for x in range(image.width()):
                seen.add(image.pixelColor(x, y).getRgb()[:3])
        # Colour carries state and nothing else, so nothing on a graph of
        # DATA may be coloured at all. Every state colour in either palette
        # is far outside this: --ok is 143 apart in the dark scheme and 101
        # in the light one.
        for pixel in seen:
            self.assertLessEqual(max(pixel) - min(pixel), 25, pixel)
        # And the line is actually there, in the shared token.
        self.assertIn(icon_module.dim_color(window._dark).getRgb()[:3], seen)
        self.assertIn(icon_module.border_color(window._dark).getRgb()[:3], seen)

    def test_it_paints_in_a_dark_scheme_too(self):
        graph = self.graph_module()
        window = self.connected()
        self.feed([1000.0 + 20000.0 * (index % 5) for index in range(30)])
        spark = window._graph._sparks[graph.RX]
        light = spark.grab().toImage()
        window._graph.set_dark(True)
        APP.processEvents()
        dark = spark.grab().toImage()
        self.assertFalse(dark.isNull())
        self.assertNotEqual(light, dark, "the scheme change changed nothing")
        window._graph.set_dark(False)

    def test_the_two_directions_scale_independently(self):
        graph = self.graph_module()
        window = self.connected()
        self.feed([1000.0, 900000.0], tx=[1000.0, 2000.0])
        self.assertEqual(window._graph._peaks[graph.RX].text(),
                         "peak 878.9 KiB/s")
        self.assertEqual(window._graph._peaks[graph.TX].text(), "peak 2.0 KiB/s")
        # A shared axis would flatten the quiet direction onto the baseline;
        # each reaches its own top instead.
        for direction in graph.DIRECTIONS:
            heights = [y for segment in window._graph._sparks[direction].segments()
                       for _x, y in segment]
            self.assertEqual(max(heights), 1.0)

    # -- what a second of history costs

    def test_a_sample_repaints_the_lines_and_not_the_fleet_table(self):
        graph = self.graph_module()
        window = self.connected()
        spark = self.counter_on(window._graph._sparks[graph.RX])
        table = self.counter_on(window._table.viewport())
        self.feed([1000.0, 2000.0, 3000.0])
        APP.processEvents()
        self.assertGreater(spark.paints, 0, "the line never repainted")
        self.assertEqual(table.paints, 0, "280 rows repainted for a sparkline")

    def test_a_shape_that_did_not_move_is_not_repainted(self):
        graph = self.graph_module()
        window = self.connected()
        spark = window._graph._sparks[graph.RX]
        self.feed([1000.0, 2000.0])
        self.assertFalse(spark.set_segments(spark.segments()))
        # Emptying an already empty buffer is what an idle window does once a
        # second for as long as it is open.
        window._graph.history().clear()
        window._graph.clear()
        counter = self.counter_on(spark)
        for _ in range(5):
            window._graph.clear()
        APP.processEvents()
        self.assertEqual(counter.paints, 0)

    def test_the_card_grabs_to_a_picture_with_both_graphs_in_it(self):
        graph = self.graph_module()
        window = self.connected()
        # Rates that actually vary: a constant one draws a flat line, which
        # is indistinguishable from a graph that does not work.
        rates = [None] + [3000.0 + 200000.0 * (1.0 - abs(index - 20) / 20.0)
                          for index in range(1, 40)]
        self.feed(rates)
        window.resize(1180, 820)
        APP.processEvents()
        pixmap = window._card.grab()
        self.assertFalse(pixmap.isNull())
        directory = tempfile.mkdtemp(prefix="catchfree-graph-shot-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "card.png")
        self.assertTrue(pixmap.save(path))
        self.assertGreater(os.path.getsize(path), 1000)
        self.assertEqual(window._graph._peaks[graph.RX].text(), "peak 198.2 KiB/s")

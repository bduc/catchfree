#!/usr/bin/env python3
"""Dev-only: a 280-device FakeBackend, for driving the fleet window offscreen.

Not part of the shipped client and not imported by it. It exists so the window
can be measured, screenshotted and looked at against a fleet the size of the
real one, without an account and without a display -- run it under
QT_QPA_PLATFORM=offscreen.

The generator is deliberately not in `backend.py`: FAKE_DEVICES is a hand-
written fixture whose five rows each stand for a case (a security update
pending, a holder with no resolvable name, a colliding LAN), and 280 rows of
generated filler would bury all five. This wraps that fixture rather than
replacing it -- the five real cases are always in the list, at their own names,
so anything measured here is measured over data that still contains them.

    QT_QPA_PLATFORM=offscreen python3 tools/fleetdemo.py --shot /tmp/fleet.png
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from catchfree.backend import FAKE_DEVICES, FakeBackend  # noqa: E402

# The shape of a real account: a few hundred customer sites, most of them
# online, a long tail that has not been seen in weeks, a scattering held by
# colleagues and a handful with firmware that needs attention.
TOWNS = ["Aalst", "Bruges", "Charleroi", "Dinant", "Eupen", "Ghent", "Hasselt",
         "Ieper", "Kortrijk", "Leuven", "Mons", "Namur", "Ostend", "Roeselare",
         "Sint-Niklaas", "Tournai", "Turnhout", "Verviers", "Waregem", "Ypres"]
KINDS = ["Bakery", "Brewery", "Cold store", "Dairy", "Foundry", "Greenhouse",
         "Laundry", "Mill", "Pumping station", "Sawmill", "Water treatment"]


def devices(count=280):
    """`count` fake devices, the five canned ones first."""
    out = [dict(device) for device in FAKE_DEVICES]
    for index in range(len(out), count):
        town = TOWNS[index % len(TOWNS)]
        kind = KINDS[(index // len(TOWNS)) % len(KINDS)]
        online = index % 7 != 0
        held = [58204] if index % 23 == 0 else []
        security = index % 11 == 0
        out.append({
            "id": 1000 + index,
            "name": "%s %s %02d" % (town, kind, index // len(TOWNS) + 1),
            "sn": "21%02d-%04d" % (index % 12 + 1, 1000 + index),
            "description": "%s site, line %d" % (kind.lower(), index % 4 + 1),
            "lanIp": "10.%d.%d.1" % (index // 250, index % 250),
            "subnetMask": "255.255.255.0",
            "online": online,
            "lastSeenAge": None if index % 37 == 0 else (index * 137) % (40 * 86400),
            "connectedUsers": held,
            "firmware": "13.2s0" if not security else "10.2s0",
            "firmwareStatus": {
                "status": 2 if security else 1,
                "statusText": "Security update available" if security else "Up to date",
                "securityUpgradeAvailable": security,
            },
        })
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=280)
    parser.add_argument("--shot", help="grab the window to this PNG and exit")
    parser.add_argument("--connect", help="connect to this device first")
    parser.add_argument("--drive", help="click Connect on this device and watch")
    parser.add_argument("--delay", type=float, default=0.0,
                        help="seconds per connect step, for watching the checklist")
    parser.add_argument("--watch", type=float, default=0.0,
                        help="pump the event loop this long before the screenshot")
    parser.add_argument("--filter", dest="chip", help="press one of the four chips")
    parser.add_argument("--search", help="type this into the search box")
    parser.add_argument("--measure", action="store_true",
                        help="time filtering and sorting at this fleet size")
    args = parser.parse_args(argv)

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from catchfree.desktop import fleet as fleet_module
    from catchfree.desktop import qt as qt_module
    from catchfree.desktop import tray as tray_module

    app = qt_module.application(argv=["catchfree-fleetdemo"])
    backend = FakeBackend(delay=args.delay, devices=devices(args.count))
    tray, window = tray_module.build(backend, account="acme", user="ann",
                                     password="secret")
    if args.connect:
        backend.connect(args.connect)
    tray.show(with_icon=False)
    tray._worker.wait_idle(20.0)
    app.processEvents()
    tray.request_snapshot()
    tray._worker.wait_idle(20.0)
    app.processEvents()

    if args.chip:
        window.select_filter(args.chip)
    if args.search:
        window.set_search_text(args.search)
    window.resize(1280, 820)
    window.show()
    app.processEvents()

    print("rows loaded: %d" % window._model.rowCount())
    for mode, label in fleet_module.FILTERS:
        window.select_filter(mode)
        print("  %-10s %d" % (label, window._proxy.rowCount()))
    window.select_filter(args.chip or fleet_module.FILTER_ALL)

    if args.drive:
        # Through the window's own controls, not through the backend: this is
        # the path a person takes, so it is the one worth watching.
        window.set_search_text(args.drive)
        app.processEvents()
        window._table.selectRow(0)
        app.processEvents()
        window._connect_button.click()
        print("clicked Connect on %r" % (window._selected_id,))
    if args.watch:
        deadline = time.time() + args.watch
        while time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        print("headline: %r / %r" % (window._headline.text(), window._detail.text()))
        for glyph, label, said in window._checklist.texts():
            print("  %s %-24s %s" % (glyph, label, said))

    if args.measure:
        _measure(app, window)
    if args.shot:
        app.processEvents()
        window.grab().save(args.shot)
        print("wrote %s" % args.shot)
    tray.shutdown()
    return 0


def _measure(app, window, rounds=20):
    """Time what a keystroke and a header click actually cost at this size."""
    needles = ["a", "ae", "aal", "aals", "aalst", "bru", "zzz", ""]
    start = time.perf_counter()
    for _ in range(rounds):
        for needle in needles:
            window.set_search_text(needle)
    elapsed = (time.perf_counter() - start) / (rounds * len(needles))
    print("filter: %.3f ms per keystroke (%d rows)"
          % (elapsed * 1000, window._model.rowCount()))

    from PyQt6.QtCore import Qt
    start = time.perf_counter()
    for index in range(rounds):
        column = index % len(window._proxy.sourceModel().rows()[0]) % 8
        window._table.sortByColumn(
            column, Qt.SortOrder.AscendingOrder if index % 2 else Qt.SortOrder.DescendingOrder)
        app.processEvents()
    print("sort:   %.3f ms per header click"
          % ((time.perf_counter() - start) / rounds * 1000))


if __name__ == "__main__":
    sys.exit(main())

"""The native desktop front end: a system tray icon, and later a fleet window.

This package is the ONLY place in catchfree allowed to import a third-party
module (PyQt6), and the boundary is drawn deliberately:

- `qt.py` is stdlib-only at module scope. Every PyQt6 import in it lives
  inside the function that needs it, so it can be imported -- and its three
  failure messages tested -- on a box with no Qt at all. It is what `cli.py`
  reaches for, and the only door into the rest of this package.
- `menu.py`, `fleet.py`, `logs.py` and `graph.py` are stdlib-only, full stop:
  what the tray's menu SAYS, what the fleet window SHOWS, what the two log
  panes show, and what the traffic graph plots -- all decided without a
  toolkit, so the wording, the state rules, the columns, the filters, the sort
  orders, the log line's grammar, the three outcomes of a device-log fetch,
  and every rule about what a missing rate means are testable bare. Anything
  that is a decision belongs in one of these four.
- `icon.py`, `tray.py`, `model.py`, `window.py`, `logpane.py` and `note.py`
  import PyQt6 at module scope, because a QObject subclass cannot be declared
  without it. Nothing imports them directly; `qt.front_end()` does, after
  `qt.load()` has already proved Qt is there. `tray.py` is the only entry
  point among them -- it owns the Bridge and builds the window and the
  disconnect-note dialog; neither the window nor the dialog owns a session,
  and both ask for things by emitting signals at the tray.

Shared display helpers -- byte counts, LAN networks, holder structure -- live
in `catchfree/display.py`, not in `cli.py`. The dependency arrow points from
every front end towards that module and never between two front ends.

That layering is the whole soft-failure story (see the spec's "Missing
libraries must fail softly"): `import catchfree.cli` must succeed with no Qt
installed anywhere, and `catchfree gui` on such a box must print one
actionable line, not a traceback.

`catchfreed` and the CLI never import anything in here.
"""

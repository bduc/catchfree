"""The native desktop front end: a system tray icon, and later a fleet window.

This package is the ONLY place in catchfree allowed to import a third-party
module (PyQt6), and the boundary is drawn deliberately:

- `qt.py` is stdlib-only at module scope. Every PyQt6 import in it lives
  inside the function that needs it, so it can be imported -- and its three
  failure messages tested -- on a box with no Qt at all. It is what `cli.py`
  reaches for, and the only door into the rest of this package.
- `menu.py` is stdlib-only, full stop: what the tray's menu SAYS, decided
  without a toolkit, so the wording and the state rules are testable bare and
  can be reused by the window when it lands.
- `icon.py` and `tray.py` import PyQt6 at module scope, because a QObject
  subclass cannot be declared without it. Nothing imports them directly;
  `qt.front_end()` does, after `qt.load()` has already proved Qt is there.

That layering is the whole soft-failure story (see the spec's "Missing
libraries must fail softly"): `import catchfree.cli` must succeed with no Qt
installed anywhere, and `catchfree gui` on such a box must print one
actionable line, not a traceback.

`catchfreed` and the CLI never import anything in here.
"""

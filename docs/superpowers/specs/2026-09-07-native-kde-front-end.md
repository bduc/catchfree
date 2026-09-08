# A native KDE front end, and the rename that makes room for it

Date: 2026-09-07
Status: approved, not yet implemented
Relates to: `2026-09-07-gui-over-loopback-http.md`, which stands — the browser UI is not going away.

## What the user asked for

A native-feeling KDE application: a system tray icon, and a real window carrying the fleet list and
its filters. The existing browser UI is renamed from `gui` to `web` and continues to exist.

## Why this is cheap, and why it was always going to be possible

`catchfree/gui/bridge.py` is 956 lines, imports nothing outside the standard library and
`catchfree.*`, and exposes every operation a front end needs: `snapshot`, `login`, `startup_login`,
`fleet`, `connect`, `disconnect`, `status`, `stats`, `logs`, `steps`, `device_log`,
`add_device_log`, `log_categories`, `get_settings`, `set_settings`, `close`.

It has no idea a browser exists. That was the point of the seam and it has held through three
delivery mechanisms now — pywebview, loopback HTTP, and next Qt. A Qt front end calls it
**in-process**: no HTTP server, no capability token, no `Host`/`Origin` checks, no CSP, no browser.
All of that machinery exists to make a *network* surface safe, and a Qt app does not have one.

| | lines | fate under Qt |
|---|---|---|
| `bridge.py` | 956 | reused unchanged |
| `server.py` | 865 | web delivery only |
| `web/app.js` + `web/style.css` | 4,266 | replaced by widgets |

Qt also removes a large part of what those 4,266 lines hand-build: `QAbstractTableModel` +
`QSortFilterProxyModel` give sorting, filtering and keyboard navigation over 280 rows as library
behaviour rather than as code we maintain and test.

## Verified before committing to this

- **The KDE tray protocol is live on this session.** `org.kde.StatusNotifierWatcher` (kded6) and
  `org.kde.StatusNotifierHost` (plasmashell) are both on the user bus. This matters specifically
  because the session is **Wayland**, where the legacy XEmbed system tray does not work at all.
  `QSystemTrayIcon` speaks StatusNotifierItem, which is what Plasma implements.
- **Bindings are packaged**: `python3-pyside6.qtwidgets` 6.8.2 and `python3-pyqt6` 6.9.1 in apt.
  Neither installed today.

## PyQt6, decided by what actually installs

The first answer here was PySide6, for its LGPL licence against PyQt6's GPLv3. That was reversed by
the machine rather than by argument: this box runs Qt 6.10.2, and apt's `python3-pyside6.*` is built
for 6.8.2 and depends on `qt6-base-private-abi (= 6.8.2)` — a package with no candidate at all. It
cannot be installed, and pinning to a *private* ABI means it will break again on the next Qt bump.

`python3-pyqt6` 6.9.1 depends only on the public Qt libraries already present and installs cleanly.
Verified afterwards: PyQt6 6.9.1 against Qt 6.9.2, `QApplication` constructs, and on the real Wayland
session `QSystemTrayIcon.isSystemTrayAvailable()` is true.

The licence consequence is real and worth stating rather than burying: **GPLv3 binds this project if
it is ever published.** There is no `LICENSE` file today, so nothing is decided yet. Switching to
PySide6 later is mechanical — a handful of import lines and signal spellings — so this is a door left
ajar, not one closed. Anyone reaching for a licence decision should read this paragraph first.

One convenient consequence: under `QT_QPA_PLATFORM=offscreen`, `isSystemTrayAvailable()` returns
**false**, while the real session returns true. The "Qt runs but there is no tray" case below is
therefore reproducible in an automated test on this very machine, rather than being a failure mode
that can only be reasoned about.

## Layout

The current `catchfree/gui/` conflates a shared brain with one delivery mechanism. Split it:

| path | what | deps |
|---|---|---|
| `catchfree/bridge.py` | every front-end decision. Moves up out of `gui/` | stdlib |
| `catchfree/web/server.py` | the loopback HTTP server | stdlib |
| `catchfree/web/assets/` | `index.html`, `style.css`, `app.js` | — |
| `catchfree/desktop/tray.py` | the tray icon and its menu | PySide6 |
| `catchfree/desktop/window.py` | the fleet window | PySide6 |
| `catchfree/desktop/model.py` | `QAbstractTableModel` over fleet rows | PySide6 |

Commands:

- `catchfree web` — what `catchfree gui` does today, unchanged apart from the name, including
  `--daemon`/`--open`/`--stop`.
- `catchfree gui` — the native application: tray icon, and the window.

A clean break, no alias. Nothing is deployed anywhere but this machine, and an alias that lingers is
a second name to keep working forever.

## The tray

The part that earns its keep: state visible without opening anything.

- The icon carries the state and nothing else — green connected, amber connecting, grey idle, red
  failed. The same rule the web UI's palette follows.
- Menu: the current connection with its uptime and throughput, Disconnect, a short list of recent
  sites to connect to, Open catchfree, Quit.
- It is a long-lived unprivileged process holding a `ServiceBackend`, exactly like any other client.
  It does **not** hold a tunnel; `catchfreed` does. Quitting the tray must not drop a tunnel, for the
  same reason closing a terminal does not.
- Events arrive through `Bridge`'s existing bounded queue and pump thread. Qt has its own event loop,
  so the callback must hand work across with a queued signal rather than touching widgets from the
  pump thread — the one genuinely new concurrency question this introduces, and the one to get right.

## The window

Fleet list and filters first, because that is what was asked for:

- `QTableView` over a `QAbstractTableModel` of fleet rows: name, serial, description, LAN, last seen,
  holder, firmware. Sorting comes from `QSortFilterProxyModel`, not from us.
- The same filters the web UI has — All / Online / Offline / Connected — and the same search across
  name, description, serial and LAN IP.
- The connection card above it: the five-step checklist while connecting, and the live statistics
  when connected.
- Native fonts, native HiDPI, native keyboard. That is the whole point; do not restyle Qt into
  looking like the web UI.

## What must not regress

- **The CLI stays standard-library only** and must never import `catchfree.desktop`. It ships as a
  zipapp.
- **`catchfreed` stays standard-library only.** No Qt anywhere near the root process.
- **PySide6 is optional, and its absence must fail softly.** See the section below; this is a
  requirement, not an aspiration.
- The device log's write guards are unchanged: `addLogLine` is still the only write, still never
  automatic, still never synthesised.

## Missing libraries must fail softly

catchfree is a working CLI on a bare server with no desktop packages, and it stays one. This was got
right for pywebview and must be got right again; it is repeated here because the earlier version was
deleted along with pywebview and the requirement outlived the code.

- `import catchfree.cli` must succeed with **no Qt installed anywhere**. Nothing outside the
  `catchfree/desktop/` modules may import PySide6, and those imports live inside the function that
  needs them, never at module scope.
- `catchfree --help` lists `gui` whether or not it can run. `list`, `status`, `connect`, `disconnect`,
  `dump`, `log`, `logout` and `web` are entirely unaffected by its absence.
- `catchfree gui` with something missing prints a short actionable message naming **which** piece is
  absent and the exact command that fixes it, then exits non-zero. **No traceback ever reaches the
  user.** A Qt import failure or a plugin failure is not a crash report; it is a missing package.
- `catchfree gui --check` reports what is and is not available and exits 0/1 without opening
  anything. That is what someone runs to find out why it will not start, and what a bug report pastes.
- **There are three distinct failure modes here, not one**, and they surface at different moments and
  need different advice:
  1. **PySide6 is not installed** — an `ImportError`, at import time.
     → `sudo apt install python3-pyside6.qtwidgets`
  2. **PySide6 is installed but Qt cannot start a GUI** — no display, or no platform plugin for this
     session. This surfaces when `QApplication` is constructed, not at import, and Qt's own message
     ("could not load the Qt platform plugin") names nothing a person can act on. Detect it before
     constructing a window if that can be done cheaply, and catch it around the construction
     otherwise. Over SSH with no display this is the expected case, and the right advice is
     `catchfree web`, which needs no display at all.
  3. **Qt starts but there is no system tray** — `QSystemTrayIcon.isSystemTrayAvailable()` is false.
     This is a bare window manager, or a Plasma session whose tray has been removed. It is **not** a
     fatal condition: the window must still open, with the tray silently skipped and one line saying
     so. Quitting must then still be possible from the window, or the app becomes unquittable.
     This is the Qt analogue of "pywebview installed but no WebKit runtime", and it is the one most
     likely to be missed, because it only appears on a machine that is not this one.
- Structure the check so a future front end degrades the same way rather than hard-wiring it to
  PySide6.
- Tests must cover every one of those paths **without uninstalling anything** — inject the failure
  and assert on the message and the exit code, and assert that `import catchfree.cli` needs no
  third-party module.

## Risks worth stating now

- **A tray icon is a long-lived process holding a Talk2M session.** The idle reaper's behaviour, and
  what happens when the session expires under a tray that is sitting in the corner doing nothing,
  needs deciding rather than discovering.
- **Wayland.** Tray works, verified. Window positioning, `activateWindow()` and raising an existing
  window from a second launch are all more restricted under Wayland than X11, and are the likely
  source of small irritations.
- **Two front ends drift.** The web UI and the Qt window will render the same data, and the CLI a
  third view of it. `bridge.py` is the guard against that — anything that decides something belongs
  there, not in a view. Every rule that has already been settled once (null renders as a dash, a
  fake backend must announce itself, `isMe` means "your other session") applies to the Qt window too
  and should be tested there rather than assumed.
- **Verification.** Qt cannot be driven the way a browser can. `QTest` and `pytest-qt` exist, and an
  offscreen platform plugin (`QT_QPA_PLATFORM=offscreen`) makes a windowless run possible in tests —
  but the lesson of this week stands: whatever cannot be exercised headlessly must be exercised by a
  person before it is called finished.

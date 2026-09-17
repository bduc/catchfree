# CLAUDE.md

Working notes for Claude Code in this repo. Read `PROTOCOL.md` before touching the protocol layer —
it is the reverse-engineering record and it is accurate; prefer it over inference.

## What this is

A Python client (`catchfree/`, stdlib only) that reimplements HMS eCatcher's Talk2M protocol so Ewon VPN
tunnels can be opened from Linux and from scripts. Reverse-engineered from eCatcher 7.0.3 for
interoperability with the user's own Talk2M Pro account. Working end to end. `catchfree.py` is the
executable entry point; `python3 -m catchfree` is the same program.

## Ground rules

- **Never put credentials in the transcript.** Not in commands, not in test scripts, not echoed from
  a file. They belong in `~/.catchfree.json` (chmod 600) or `CATCHFREE_*` env vars. Never run the XML-RPC
  transport with `verbose=True` on a real login — that prints the request body, password included.
- **Never dump `userCertificate`.** Its `pvk` field is the OpenVPN private key. `cmd_dump` redacts it;
  keep it that way.
- **Test against the live API carefully.** It is production Talk2M, not a sandbox:
  - Use a deliberately non-existent account name (e.g. `zz-no-such-account-zz`) when probing
    authentication behaviour, so no real account collects failed-login attempts or a lockout.
  - `Session.stop("bogus-token")` is a safe read-only probe for transport-level questions — it
    returns fault 1051 without touching any account state.
  - Do **not** call `connectDevice`/`disconnectDevice`/`wakeup` casually. They act on real hardware
    and disconnect whoever that Talk2M user currently has connected.
  - Everything under `Devices`, `Users`, `UserGroup`, `DevicePool`, `Account` also has `add`,
    `update`, `delete`, `enable`, `disable` methods. Only ever call the getters — with one
    documented exception, below.
- **`Device.addLogLine` is the one write, and the only one.** The user asked for eCatcher's
  "leave a message when you disconnect" (`catchfree disconnect --note`), so this deliberately
  breaks the getters-only rule, as narrowly as it can be broken. Rules for it:
  - It fires only because a person typed text and confirmed it. Never on a timer, never as a
    side effect of connecting, disconnecting, rendering or polling, and never with default text —
    there is no automatic "session ended" line.
  - An empty, whitespace-only or non-string message writes nothing at all (`backend.log_message`
    decides this once, and `ServiceBackend`, the daemon and the CLI all go through it).
  - A refused write is reported, never retried. One note must not become two.
  - The line is permanent: `Devices/Device.java` and `Users/User.java` expose `getLog`,
    `getLogLines` and `addLogLine` and nothing else — no delete, no edit, at any level.
    It is visible to everyone on the account.
  - No other write may be added anywhere. `tests/test_direct_backend.py` pins the exact set of
    API calls `backend.py` makes, so a new one fails the suite rather than review.
- **Don't redistribute `src/`** — decompiled HMS code, local reference only, gitignored.
- **The daemon runs as root.** Everything it can reach must stay standard-library only, and
  `rpc.scrub` runs on everything leaving the process — it is the only process holding both the
  password and the OpenVPN private key, and its clients are unprivileged.

## Traps that already cost hours

Verified the hard way; do not re-derive:

1. **API host is `client.api.talk2m.com`** (`Model.getServerName()`). The `as.pro.talk2m.com` in
   `ecatcherConfig.xml` and in HMS's own `Example.java` is dead — a static file that faults
   `1100 no longer supported` for every request, whatever you send.
2. **Login must use `Session.startAndGetInfoWithSecondStep`**, 2FA or not. The legacy
   `startAndGetInfo` answers `1001 InvalidClient` ("Client not found"). This is not about the UUID.
3. **`ClientInfo.uniqueID` is the application id**, hardcoded `4A356906-CE21-11DE-9CEA-618356D89593`.
   Not the machine's `<ClientUniqueId>`, which feeds `clientIdentification` instead.
4. **Remote class ≠ URL module.** `Connections/index.php` serves `Connection.connectDevice`. The
   mapping is in `REMOTE_CLASSES`.
5. **The VPN is `dev tap`**, layer 2, hardcoded in eCatcher. Not tun.
6. **Keep `comp-lzo`.** The server pushes `comp-lzo no`, meaning framing present, compression off.
   Dropping the directive causes a silent framing mismatch, not a clean error.
7. **Chromium caches the web UI's assets across review passes.** Reopening the web UI in an
   already-running or default-profile Chromium can silently serve a stale copy of
   `catchfree/web/assets/` instead of what's on disk now — you review old files and draw the wrong
   conclusion. The server sends `Cache-Control: no-store`, which is the fix for a reload; it is not
   the fix for a profile that already has the old file. Force a fresh `--user-data-dir` for every
   review pass; this cost real time during phase 3.
8. **The web UI's loopback server is a security surface, not plumbing.** `catchfree/web/server.py`
   holds a Talk2M password and can command the daemon, and it is reachable by any page the user's
   browser visits. Its defences are listed at the top of that file and each has a test in
   `tests/test_web_server.py`: the token goes in a request **header** (never a cookie, never a query
   string on `/api` — that is the entire CSRF defence), `Host` must be the loopback address and port
   being served, a foreign `Origin` is refused, no CORS header is ever emitted, and `/api` dispatches
   through an explicit table of bound `Bridge` methods rather than `getattr`. Do not add a second,
   "more convenient" way to authenticate; that is what a second thing to get wrong looks like.
9. **Updating the checkout does not update the daemon.** `catchfreed` runs from the installed copy at
   `/usr/lib/catchfree/`; editing `catchfree/` here changes nothing it does until that copy is
   reinstalled and the service restarted (`mise run deploy`, or by hand — see README's "Upgrading").
   Forgetting this has already produced two confident wrong conclusions in one day: "the web UI's stats
   panel is broken" (the daemon predated the `stats` method) and "Talk2M doesn't send `lastSeen`" (the
   daemon predated the field). Both were a stale daemon, not a code bug. The client now detects this
   itself — `ServiceBackend.hello()` against `service.METHODS`/`fleet_rows()`'s own keys, see
   `service.check_skew`/`describe_skew` — and prints a `warning:` naming what is missing and the fix
   rather than the raw symptom; the web UI shows the same fact as a band under its topbar. Trust that
   warning before re-deriving the theory this trap records.
   **It also compares a build fingerprint** (`service.PACKAGE_BUILD`, in `hello()`'s `build`): a
   digest of the `.py` files each side imported. Methods and versions only diverge when the *shape*
   changes, which almost no edit does — a behaviour fix leaves all three identical while the two run
   different code, so the warning was silent for exactly the changes most often deployed. The digest
   is read once at import and never re-read, so a daemon whose files were replaced without a restart
   reports what it is *running*, not what is on disk. An absent `build` (an older daemon) and an
   unreadable package both mean "cannot tell", never "differs" — do not "simplify" either into a
   truthy check. Since `mise run link`, `catchfree` follows the checkout, so this skew is now the
   normal state between an edit and a deploy rather than an occasional one.
10. **A Qt platform-plugin failure does not raise — it aborts.** `QApplication([])` with no usable
    plugin calls `qFatal()`: a four-line diagnostic naming nothing actionable, then `abort()` —
    SIGABRT, exit 134, a core dump, and **no Python exception to catch**. Verified here with
    `QT_QPA_PLATFORM=no-such-platform` and with `DISPLAY`/`WAYLAND_DISPLAY` unset. `try:` around the
    construction is therefore worthless. `catchfree/desktop/qt.py` handles it twice: an environment
    check before Qt is ever asked (the SSH case), and a `qInstallMessageHandler` that intercepts the
    fatal message and leaves through `os._exit(1)` before the abort. Do not "simplify" either away.
11. **Never run anything Qt without `QT_QPA_PLATFORM=offscreen`.** `DISPLAY` and `WAYLAND_DISPLAY`
    are set in this repo's shell, and a stray `QSystemTrayIcon.show()` or `QWidget.show()` puts a
    real icon or window on the user's desktop. `tests/test_desktop_tray.py` forces it in
    `setUpModule` and then *asserts* `platformName() == "offscreen"`, skipping rather than drawing.
    Offscreen is also useful rather than merely safe: it genuinely reports
    `isSystemTrayAvailable()` false, which is how the no-tray path is tested on a machine with a
    perfectly good tray.

## Layout

| path | what |
|---|---|
| `catchfree/errors.py` | fault codes -> human messages |
| `catchfree/protocol.py` | XML-RPC client, `REMOTE_CLASSES`, login |
| `catchfree/vpn.py` | ovpn config, openvpn process, route planning |
| `catchfree/session.py` | `ConnectSession`: the connect state machine, emits events |
| `catchfree/dump.py` | `collect()`: everything the read-only API exposes |
| `catchfree/stats.py` | interface counters from `/sys/class/net`, rates by differencing samples, latency/loss via `ping` |
| `catchfree/backend.py` | `Backend` interface + `DirectBackend` + `FakeBackend`; also the per-device Talk2M logbook, including `add_device_log` — the one write |
| `catchfree/rpc.py` | wire format (newline-delimited JSON) and `scrub`, the redaction every frame leaving the daemon passes through |
| `catchfree/daemon.py` | `catchfreed`: the privileged service — owns the `Backend`, the socket, the idle reaper |
| `catchfree/service.py` | `ServiceBackend`: the `Backend` interface spoken over the daemon's socket, for unprivileged clients |
| `catchfree/cli.py` | argparse, commands, credentials, `main()` |
| `catchfree/display.py` | the display helpers every front end shares — byte counts, relative ages, LAN networks, firmware, holder structure. Stdlib only. Moved out of `cli.py`: a GUI importing from the command line is the arrow pointing backwards. Wording that is deliberately different per front end does NOT live here |
| `catchfree/__main__.py` | `python3 -m catchfree` entry point |
| `catchfree.py` | executable entry point; the CLI lives in `catchfree/cli.py` |
| `catchfree/bridge.py` | all front-end logic, stdlib-only, no transport in it, shared by every front end; also settings persistence (`~/.config/catchfree/config.json`) |
| `catchfree/web/server.py` | the loopback HTTP server that exposes `Bridge` to the browser, and the security model around it |
| `catchfree/web/urlfile.py` | where a backgrounded (or `--foreground`, self-registered) `catchfree web`/`catchfree gui` publishes itself -- `web.json`/`gui.json`, one shared module |
| `catchfree/web/assets/` | `index.html`, `style.css`, `app.js` — no build step, no npm |
| `catchfree/desktop/qt.py` | the ONLY door into the Qt front end: the three soft-failure modes, `--check`, and where the optional branding icon is looked for (`branding_icon_path`, stdlib-only, so it is tested on a box with no Qt). Stdlib-only at module scope — every PyQt6 import is inside a function |
| `catchfree/desktop/menu.py` | what the tray's menu *says*, decided without Qt: the five icon states, the headline, uptime/throughput, the recent list. Stdlib only |
| `catchfree/desktop/fleet.py` | what the fleet *window* shows, decided without Qt: the eight columns, the search, the four chips, the sort keys, the checklist, the recent-id codec, and what the Gateway row links to (`gateway_url`/`connection_links` -- port 80 implicit, a bare IPv4 or no link at all). Stdlib only |
| `catchfree/desktop/graph.py` | what the card's two traffic sparklines plot, decided without Qt: the minute of history, ageing by the clock, a null rate as a *gap* (never a zero), the auto-scaled axis, the peak label, the unit→pixel geometry. Stdlib only |
| `catchfree/desktop/logs.py` | what the two *log panes* show, decided without Qt: a log line's grammar, newest-first, the device log's three outcomes, the two session sources. Stdlib only |
| `catchfree/desktop/icon.py` | the tray icon, painted with `QPainter` — **the tray ships no PNGs and must not**: its five states are carried by shape as well as colour, so a static image there is a logo where an indicator was. `window_icon()` is the one exception and is the WINDOW's, never the tray's: an optional file the user supplies (eCatcher's, in practice — HMS's artwork, so it stays out of git like `src/`), absent by default, and `None` rather than a fallback when missing or undecodable. Follows the session's colour scheme, so the palette is `style.css`'s two blocks |
| `catchfree/desktop/tray.py` | `QSystemTrayIcon`, its menu, and the two thread crossings (`EventRelay`, `Worker`). Owns the Bridge, the poller and the window |
| `catchfree/desktop/model.py` | `FleetModel` (`QAbstractTableModel`) + `FleetProxy` (`QSortFilterProxyModel`). Decides nothing; `fleet.py` does |
| `catchfree/desktop/window.py` | the fleet window. Holds no session: it renders what the tray hands it and emits intents back. Owns the selection, and therefore the debounce that keeps a device-log fetch to one per site someone stopped on. Its `_Facts` is the ONE place in the package that renders markup -- the Gateway row's anchor, built only from an address `fleet.gateway_url` vouched for, escaped anyway, and with `openExternalLinks` off so the click leaves as an intent and the tray opens it. `_Facts.clear()` empties the readout when the tunnel drops, alongside the traffic graph and for the same reason: hiding an anchor is not removing it |
| `catchfree/desktop/logpane.py` | the two panes under the table: **History** (Talk2M's own logbook for the selected device) and **Session log** (this client's events, `all/session/openvpn`). `QPlainTextEdit`, so a log line containing markup is characters and not HTML — no `setHtml` anywhere in the package |
| `catchfree/desktop/note.py` | the disconnect-note dialog (`NoteDialog`). Holds no session either: emits `save_requested`/`skip_requested`/`quit_requested`, tray.py does the one write |
| `tools/fleetdemo.py` | dev-only: the window against a generated 280-site fleet, for measuring and screenshotting offscreen |
| `packaging/catchfreed.service` | the systemd unit for `catchfreed` |
| `tests/` | the suite; see `tests/README.md` |
| `PROTOCOL.md` | protocol map, call sequence, fault codes, verification status |
| `README.md` | user-facing docs |
| `docs/superpowers/specs/` | design docs, including the web UI + privileged service design |
| `docs/superpowers/plans/` | implementation plans, including phase 1 package refactor |
| `src/xmlrpc-client/` | decompiled Talk2M SDK — the interfaces under `xmlrpc/*/` *are* the API docs |
| `src/ecatcher/` | decompiled eCatcher app; `Model.login`, `ConnectionController`, `OpenVpnManager`, `gui/workers/StartConnectionWorker` hold the real flow |

`src/` is gitignored and may be absent on a fresh clone; see README for how to regenerate it with CFR
from a Windows eCatcher install.

## Conventions

- Python 3.9+. Standard library only everywhere except `catchfree/desktop/`, which is the one
  dependency boundary and the next bullet.
- One package, not one file. `catchfree/` holds the client; `catchfree.py` is the executable
  entry point. The privileged process stays standard-library only and ships as readable
  source — no third-party code runs as root. **The only third-party import in the tree is PyQt6
  inside `catchfree/desktop/`**: the CLI, the daemon and the web UI stay stdlib-only and ship as a
  single zipapp, and `import catchfree.cli` must keep working on a box with no Qt at all.
  `tests/test_desktop.py` enforces both halves — an import scan over `catchfree/`, and a subprocess
  that blocks `PyQt6` in `sys.meta_path` and then runs the CLI.
- **The desktop front end fails softly, in three distinct modes**, and this is a requirement rather
  than a nicety (see the spec). No PyQt6 → name the apt package. Qt cannot start → point at
  `catchfree web`, which needs no display. Both end in one short line and a non-zero exit; **no
  traceback ever reaches the user**. The third — no system tray — is **no longer fatal**: the fleet
  window opens, one line says there is no icon, Quit comes from the window (its button or Ctrl+Q),
  and `--check` reports it beside an exit code of **0**. `catchfree gui --check` reports all three
  without opening anything.
- **The web UI installs nothing.** `catchfree web` binds a loopback port, prints a URL carrying a
  one-time token, and opens the user's browser at it. No venv, no system package, no `--check`.
- **`web` and `gui` share one vocabulary**: no flags backgrounds (prints the URL / shows the window
  and tray, then returns the prompt), `--foreground` stays attached with Ctrl-C as the way out,
  `--open` reaches an already-running one (a browser for `web`, `SIGUSR1` asking the process to raise
  its own window for `gui` -- a second process cannot call `activateWindow()` on the first one's
  window, and Wayland restricts even self-raising to a best-effort request) and never starts one,
  `--stop` (`SIGTERM`) ends it either way it was started. `--no-browser` (web only) prints the URL
  instead of opening one. Only `--foreground` exits when the last web tab closes; backgrounded, both
  run until `--stop`. There is no `--daemon` flag any more -- backgrounding is the default, clean
  break, no alias. Both publish themselves the same way, via `catchfree/web/urlfile.py`
  (`web.json`/`gui.json`) so a later `--open`/`--stop` invocation -- a separate process with no memory
  of the first one's argv -- can find them; `gui.json` carries only a pid (no capability token: a
  `kill(2)` is already scoped to this uid by the kernel, unlike the web server's loopback socket,
  which any local process can open).
- `%`-formatting and plain `subprocess`, matching what is there.
- Platform-dependent behaviour goes behind `IS_WINDOWS` (`is_admin`, `find_openvpn`, `route`,
  the openvpn log regexes). Linux is the target; Windows support exists for testing next to eCatcher.
- Every API call in `dump` goes through `_collect`, which records a fault per key instead of aborting
  — many calls are role-gated and fail for non-admin users.

## Checks

```bash
python3 -m unittest discover -s tests -t . -v   # the suite: stdlib only, no network, no root
node --test tests/js/*.test.js                  # the front end: node's own runner, no npm
python3 -m py_compile catchfree.py
./catchfree.py list                        # cheapest live end-to-end check; the canary
                                                 # after HMS updates
```

The suite covers the pure logic — ovpn config, endpoint choice, openvpn log parsing, route conflict
planning, fault translation, the connect state machine, dump redaction — plus the web server's whole
security model, endpoint by endpoint (`tests/test_web_server.py`). It never calls Talk2M. Live calls
are still the only proof the protocol matches, so run `list` after touching transport or login.

The desktop front end is split across five files for the same reason its package is. Three need no
Qt at all: `tests/test_desktop.py` (the menu's wording and state rules, the three soft-failure
messages, and the subprocess that blocks `PyQt6` outright), `tests/test_desktop_fleet.py` (the
window's columns, search, chips, sort keys, holder wording, checklist, recent-id codec and every
rule the traffic graph draws by — what is held, how it ages, a null as a gap, the peak) and
`tests/test_desktop_logs.py` (a log line's grammar, newest-first, the device log's three outcomes,
the two session sources). Two drive a real `QApplication` under `offscreen` and skip whole when
PyQt6 is absent, so the suite still runs on a bare box: `tests/test_desktop_tray.py` — the queued
signal proved to run its slot on the GUI thread and not the emitter's, a slow or raising slot proved
not to reach Bridge's pump thread, and Quit proved not to disconnect — and
`tests/test_desktop_window.py`, which loads 280 rows, counts each filter, connects through the
window's own button, watches the checklist advance, and proves that arrowing across sixty rows costs
exactly one `device_log` call and that a line containing `<script>` comes out as characters. It also
grabs the painted sparklines and reads their pixels back: nothing on a traffic graph may be
coloured, because colour carries state and a rate is data.

Anything asserting on a widget's `isVisible()` has to `show()` the window first: Qt answers "is this
on screen", not "would this be drawn", so every child of a hidden window reports False regardless of
its own state. Offscreen, so nothing appears on anyone's desktop.

`tests/js/` is the web layer's own suite: `tests/js/dom.js` is a hand-cut DOM (no npm, no jsdom, no
`package.json`) and `harness.js` runs the real `index.html` + `app.js` in a `node:vm` context, with a
fake clock and a transport whose `/api/snapshot` can be held open — which is how the daemon really
behaves during a connect. `tests/js/server.test.js` runs that same `app.js` against the **real**
server, fetching the assets from it over the socket: there is no stand-in for `bridge.py` anywhere in
the suite any more, which is the whole point of the move off pywebview.
`tests/test_js_frontend.py` runs the lot from the Python suite too, and skips cleanly when `node` is
absent.

Reviewing the web UI in a browser is just the program (`--no-browser` so nothing opens on the reviewer's
screen, a fresh profile so nothing is served from cache — trap 7):

```bash
python3 -m catchfree --backend fake web --no-browser        # backgrounds; prints http://127.0.0.1:PORT/?t=...
chromium --headless=new --user-data-dir=$(mktemp -d) --dump-dom "$URL"
python3 -m catchfree web --stop                              # when done -- it keeps running otherwise
```

Reviewing the tray means running it — and running it means it appears on the user's real panel, so
ask before you do. Everything that can be reviewed headlessly is in the suite; what cannot be is the
icon against a live Plasma panel in both colour schemes, the menu's typography, and left-click
behaviour on Wayland.

```bash
QT_QPA_PLATFORM=offscreen python3 -m catchfree --backend fake gui --check   # safe, opens nothing
```

`CATCHFREE_BACKEND=fake` runs any command against canned data, with no account and no network.

## Open work

See "Not built yet" in README: stunnel/443 fallback, multi-device sessions, and the desktop fleet
window (`catchfree gui` is the tray only). Also outstanding and non-technical: getting HMS's written
OK for third-party client use.

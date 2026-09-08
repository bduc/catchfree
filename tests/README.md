# Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

Standard library only, no network, no root, no Talk2M account. Every test that would otherwise reach
the API, openvpn or the route table uses an injected fake — see `ConnectSession`'s `tunnel_starter`
and `route_applier` arguments, and `catchfree.backend.FakeBackend`.

What is deliberately not covered here, because only production can answer it: that the XML-RPC
transport, the login call and the fault codes still match what HMS serves. `./catchfree.py list`
is that check.

## The desktop front end

Five files, split the way the package is: three that need no Qt, two that drive a real
`QApplication`.

`test_desktop.py` needs no Qt at all: the menu's wording and state rules (`catchfree/desktop/menu.py`),
the three soft-failure messages, and a subprocess that pushes a `PyQt6`-blocking finder onto
`sys.meta_path` and then runs the CLI — which is how "works on a bare server" is proved without
uninstalling anything.

`test_desktop_fleet.py` needs no Qt either: the fleet window's own decisions
(`catchfree/desktop/fleet.py`) — the eight columns, the search haystack, the four chips, the sort
keys, the holder wording, the security marker, the checklist, the recent-id codec — plus the shared
formatters in `catchfree/display.py` and a scan proving no front end imports from `cli.py`.

`test_desktop_logs.py` needs no Qt either: the two log panes' decisions
(`catchfree/desktop/logs.py`) — how much of a log line is ever parsed (the leading timestamp, and
nothing else), that a line which does not match is rendered whole rather than dropped, newest-first,
the device log's three outcomes told apart (entries, no entries, a refusal — and a partial block
counts as a refusal, because eCatcher only trusts `lines` when `code == 0`), and the two session
sources. There is no third source: `session.Event` has no source field, so an "API" chip would
filter a list that can never match it.

`test_desktop_tray.py` drives a real `QApplication`. It forces `QT_QPA_PLATFORM=offscreen` in
`setUpModule` and then asserts the platform actually is offscreen, skipping rather than risking a
tray icon or a window on the reviewer's desktop; it skips whole when PyQt6 is missing. Offscreen is
not only safe, it is load-bearing: it genuinely reports `isSystemTrayAvailable()` false, so the
"Qt runs but there is no tray" path is exercised for real on a machine that has a tray. The two
tests worth reading first are the one asserting the queued signal's slot runs on the GUI thread and
*not* on the emitting one, and the one asserting Quit never reaches `disconnect()`.

`test_desktop_window.py` drives the window under the same rules: 280 rows loaded, every filter
counted, a connect made through the window's own button with the checklist watched as it advances,
and Quit proved not to drop a tunnel against a backend whose `owns_tunnel` is False — a plain
`FakeBackend` owns its tunnel and legitimately ends it on release, which would hide the bug. The log
panes' Qt half is here too: arrowing across sixty rows proved to cost exactly one `device_log` call
(the debounce), a poll that re-renders the fleet proved to cost none, an answer for a row nobody is
on any more proved to be dropped rather than drawn, and a line containing `<script>` proved to come
out as those nine characters.

Two Qt traps this file exists to remember. **A hidden window's children all report `isVisible()`
False** whatever their own state is — Qt answers "is this on screen", not "would this be drawn" — so
anything asserting on the connection card has to `show()` the window first. And **the fleet a
`FakeBackend` answers with is timestamped at construction**, so two backends built a moment apart
are not equal; a test checking that `set_rows` does not reset must copy one list, not build two.

`tools/fleetdemo.py` is the same window against a generated 280-site fleet, for measuring and
screenshotting by hand. It is not part of the suite:

```bash
QT_QPA_PLATFORM=offscreen python3 tools/fleetdemo.py --measure --shot /tmp/fleet.png
```

## The front end

```bash
node --test tests/js/*.test.js
```

`tests/js/` covers `catchfree/web/assets/`, under the same rules the Python lives under: no npm, no
`package.json`, no third-party dependency — node's built-in test runner over a hand-cut DOM
(`dom.js`) and a loader (`harness.js`) that parses the real `index.html` and runs the real `app.js`
in a `node:vm` context.

`server.test.js` is the one to read first, and the reason the rest can be trusted. It starts the
actual command — `catchfree web --backend fake --no-browser` — fetches `index.html` and `app.js`
**from it**, and drives the page over node's own `fetch` against its loopback port, so the fleet it
renders and the events it receives come out of real Python. There is no stand-in for `bridge.py`
anywhere in this directory: the one that used to exist (`mock-bridge.js`) hid three integration bugs
and was deleted along with the webview it existed for.

`transport.test.js` covers the half of the security model that lives in the browser — the capability
token is read from the URL once, stripped from the address bar, and sent in a header on every
request; no cookie, no query string, and a password only ever in a POST body — plus the SSE reader
and the permanent "fake data" marker. The server's half is `tests/test_web_server.py`.

Two test doubles carry most of the weight in the other files:

- a **fake clock** (`clock.tick(ms)`), because the stats poll and the uptime counter are 1 Hz
  intervals and a test must not wait on wall time for them;
- a transport whose **`/api/snapshot` can be held open** (`bridge.hold()` / `.release()`). That is
  not a contrivance: `ServiceBackend` has one socket and `daemon.py` serves one request per
  connection at a time, so a `snapshot()` issued during a connect gets no answer until the connect
  returns. Under `--backend fake` it is instant and the difference is invisible, which is exactly
  how a bug lived there — see `connecting.test.js`. A real server will not do this on demand, which
  is the one thing the double is for.

`tests/test_js_frontend.py` runs the same suite from the Python one and skips when `node` is missing;
the Python suite stays runnable on a bare box.

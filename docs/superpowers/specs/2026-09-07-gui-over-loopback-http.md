# The GUI moves from pywebview to a loopback HTTP server

Date: 2026-09-07
Status: implemented (`catchfree/gui/server.py`, `tests/test_gui_server.py`, `tests/js/`)
Supersedes: the delivery half of `2026-09-04-talk2m-gui-design.md`. That document's UI design —
the surfaces, the adaptive card, the staged checklist, the visual direction — stands unchanged.

## Why

The pywebview delivery was chosen for a desktop-app feel. In practice it cost more than it bought,
and one of its costs was not visible until the GUI met a real user.

**The decisive reason is not convenience, it is verifiability.** Under pywebview the page obtains
its bridge from `window.pywebview.api`, injected asynchronously into the webview. Nothing else can
provide that object, so developing or reviewing the UI in an ordinary browser required a stand-in:
`mock-bridge.js`, a second implementation of the bridge contract, written by hand to match
`bridge.py`.

Everything about the GUI was then verified against that stand-in — screenshots, DOM probes, twelve
task reviews and a whole-branch review. All of it agreed, because all of it was reasoning about the
same simulation. The first three defects a real user hit were each at the seam the simulation
replaced:

1. the fixture won a race against the real bridge and served 280 invented sites as the user's fleet,
   in a window whose buttons open VPN tunnels to industrial machinery;
2. the GUI could only recognise a login it had performed itself, so it demanded one even when the
   daemon already held a session and a live tunnel;
3. it never read `~/.catchfree.json`, which the spec required and every other command honours.

None are layout bugs. All three are integration bugs at the mocked boundary.

Over HTTP there is no such boundary. `app.js` calls real Python in every environment — a developer's
Chromium, a headless test run, and the user's browser are the same path. The fixture is deleted, not
improved.

The secondary reasons are real but would not on their own have justified the change:

- **Standard library only.** `http.server` ships with Python. The GUI stops being the one part of
  the project that needs `pywebview`, `gir1.2-webkit2-4.1`, a venv, and PyInstaller to ship.
- **Works over SSH.** Forward the port and drive it from a laptop. For a tool whose whole purpose is
  reaching remote sites, that is worth more than a window frame.
- **Windows and macOS need no per-platform toolkit**, which removes most of what phases 4 and 5 were
  for. Note macOS still cannot run `connect` — there is no tap device — so it gains a viewer, not a
  client.
- Real developer tools, for a person and for an agent.

## What this costs, and it is the only serious cost

The bridge acquires a network surface it did not have. `js_api` was an in-process call; a loopback
socket is reachable by every process on the machine and, without care, by any web page the user
visits. The process holds a Talk2M password and can command a daemon that opens VPN tunnels.

This is a solved problem — Jupyter, `cargo doc --open`, countless dev servers — but it is only
solved when it is done deliberately.

### The security model

Non-negotiable, and to be reviewed as a unit rather than as incidental detail:

- **Bind `127.0.0.1` explicitly.** Never `0.0.0.0`, never a hostname that might resolve outward.
  Prefer an ephemeral port; print the chosen URL.
- **A capability token per launch**, from `secrets.token_urlsafe`, generated fresh on every start and
  never written to disk. The browser is opened at `…/?t=<token>`.
- **`app.js` reads the token once, then removes it from the address bar** with
  `history.replaceState`, so it does not linger in history, in a bookmark, or in a `Referer`.
- **Every API request carries the token in a request header**, not a cookie. This is the whole CSRF
  defence and it is why no cookie is used: a cross-origin page cannot read the token, and cannot set
  a custom header without a CORS preflight, which the server refuses. There is no ambient authority
  for a hostile page to ride.
- **Reject any request whose `Host` header is not the loopback address and port we are serving**, and
  any request carrying an `Origin` that is not our own. This is the DNS-rebinding defence: an
  attacker who points `evil.example` at `127.0.0.1` still fails the `Host` check.
- **Emit no CORS headers at all.** Same-origin only, by omission.
- **Constant-time token comparison** (`hmac.compare_digest`).
- **Serve exactly the files in `catchfree/gui/web/`**, resolved and confirmed to be inside that
  directory after `realpath`. No user-controlled path ever reaches the filesystem layer.
- **`Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'
  data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'`, plus
  `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. The assets already need no
  network, so this costs nothing and is not aspirational.
- **The server exits when the last client goes away**, and on `Ctrl-C`. A forgotten tab must not
  leave a credential-holding server running for days.
- **Credentials keep every existing protection.** They arrive in a POST body, never a URL, never a
  log line, never a query string. `Bridge`'s redaction is unchanged and still applies.

### What is explicitly NOT claimed

This protects against a hostile *web page* and against accidental exposure to the network. It does
**not** protect against a hostile *local process running as the same user* — such a process can read
the token from the command line of the browser it can already see, or simply read
`~/.catchfree.json` directly. That is the same trust boundary the CLI has always had, and it is not
made worse here. It is stated so nobody later mistakes the token for a defence it is not.

## Shape

```
catchfree gui
  |
  +-- http.server on 127.0.0.1:<ephemeral>, ThreadingHTTPServer
  |     GET  /                     -> index.html          (token accepted here, then stripped)
  |     GET  /style.css, /app.js   -> static, from gui/web only
  |     POST /api/<method>         -> Bridge.<method>(**json_body)  [token header required]
  |     GET  /events               -> text/event-stream, the Bridge's event queue
  |
  +-- Bridge (unchanged: stdlib only, holds every decision)
        |
        +-- ServiceBackend -> the daemon's Unix socket -> the tunnel
```

`/events` replaces `window.evaluate_js` as the push channel. Server-sent events are one-way,
server to client, which is exactly the shape of the daemon's event stream, and `EventSource` is
built into every browser. The `Bridge`'s existing bounded queue and pump thread already decouple
delivery from the openvpn stdout thread; that machinery is reused, not replaced.

## What is deleted

- `catchfree/gui/app.py` — the pywebview shell
- `catchfree/gui/web/mock-bridge.js` — the fixture, and the class of bug it created
- `requirements-gui.txt`, and the GUI venv
- `catchfree gui --check` and the dependency probing in `catchfree/gui/deps.py`, which existed only
  to explain missing desktop packages
- the `?mock=1` opt-in, which no longer has anything to opt into

## What is kept

- `catchfree/gui/bridge.py` entire, including `get_settings`/`set_settings` and their tests
- `index.html`, `style.css`, and `app.js` apart from how it reaches the bridge
- `tests/js/` — retargeted at the real server rather than the fixture

## Credentials at startup

Unchanged from the original design, and still unimplemented: `~/.catchfree.json` and the
`CATCHFREE_*` environment variables are read as defaults. With complete credentials the GUI logs in
on startup and opens on the fleet; without them, or on refusal, it shows the login screen with the
account and user pre-filled and the real error visible. This is what every other subcommand already
does, and a box set up for the CLI should need no second setup for the GUI.

## Verification, which is the point of the change

Every claim about this GUI is to be demonstrated against the real server, driven by a real browser.
No claim rests on a fixture, because there is no longer a fixture.

- headless Chromium against the running server, for layout and for behaviour — **done**: the fleet
  renders, the five connect steps arrive over `/events`, and the console is clean
- the same server driven by the JS suite — **done**: `tests/js/server.test.js` starts the real
  command, fetches the assets from it, and drives the page over a real socket
- and the slice that has never once been executed end to end: the browser, the real `Bridge`, a real
  `ServiceBackend`, the running daemon, the user's own account, one real device. **Still not done.**

Until that last one has been done, the GUI is not finished, whatever the test count says.

One deviation from the shape above, decided while implementing it: `/events` is read with `fetch`
and a stream reader rather than with `EventSource`. `EventSource` cannot set a request header, and
the only alternative -- `/events?t=<token>` -- would put the capability back in a URL on the first
request and on every reconnect after it, which is exactly what stripping the address bar exists to
prevent. The wire format is unchanged; only the client is hand-rolled, in about forty lines.

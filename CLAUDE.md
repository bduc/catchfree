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
    `update`, `delete`, `enable`, `disable` methods. Only ever call the getters.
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
7. **Chromium caches the GUI's web assets across screenshot reviews.** Reopening `tools/screenshot.py`
   output, or the raw `index.html`, in an already-running or default-profile Chromium can silently
   serve a stale copy of `catchfree/gui/web/` instead of what's on disk now — you review old files and
   draw the wrong conclusion. Force a fresh `--user-data-dir` (or a brand-new profile) for every
   review pass; this cost real time during phase 3.
8. **The browser fixture is opt-in, and must stay that way.** `catchfree/gui/web/mock-bridge.js`
   loads only for a URL carrying `?mock=1` — `index.html` does not reference it, `app.js` fetches it
   and only then, and the fixture re-checks the query string itself. Do not "simplify" that back
   into a `<script>` tag with a guard: pywebview publishes `window.pywebview` **asynchronously**, so
   any "is the real bridge here yet?" test can be asked before the answer exists. That is exactly
   what shipped once — the fixture won the race, claimed `window.catchfree`, and the window showed
   280 invented Belgian sites as the user's fleet, with a Connect button on every one.
   `tests/js/bridge.test.js` fails in five places if this is undone.

## Layout

| path | what |
|---|---|
| `catchfree/errors.py` | fault codes -> human messages |
| `catchfree/protocol.py` | XML-RPC client, `REMOTE_CLASSES`, login |
| `catchfree/vpn.py` | ovpn config, openvpn process, route planning |
| `catchfree/session.py` | `ConnectSession`: the connect state machine, emits events |
| `catchfree/dump.py` | `collect()`: everything the read-only API exposes |
| `catchfree/stats.py` | interface counters from `/sys/class/net`, rates by differencing samples, latency/loss via `ping` |
| `catchfree/backend.py` | `Backend` interface + `DirectBackend` + `FakeBackend` |
| `catchfree/rpc.py` | wire format (newline-delimited JSON) and `scrub`, the redaction every frame leaving the daemon passes through |
| `catchfree/daemon.py` | `catchfreed`: the privileged service — owns the `Backend`, the socket, the idle reaper |
| `catchfree/service.py` | `ServiceBackend`: the `Backend` interface spoken over the daemon's socket, for unprivileged clients |
| `catchfree/cli.py` | argparse, commands, credentials, `main()` |
| `catchfree/__main__.py` | `python3 -m catchfree` entry point |
| `catchfree.py` | executable entry point; the CLI lives in `catchfree/cli.py` |
| `catchfree/gui/bridge.py` | all GUI logic, stdlib-only, no webview import; also settings persistence (`~/.config/catchfree/config.json`) |
| `catchfree/gui/app.py` | the pywebview shell — the only module in the project allowed a third-party import |
| `catchfree/gui/web/` | `index.html`, `style.css`, `app.js`, `mock-bridge.js` — no build step, no npm |
| `tools/screenshot.py` | dev-only visual-review harness; needs `playwright` (not installed by default) in its own venv |
| `requirements-gui.txt` | the GUI's one third-party dependency (`pywebview`), installed only in the GUI's own venv |
| `packaging/catchfreed.service` | the systemd unit for `catchfreed` |
| `tests/` | the suite; see `tests/README.md` |
| `PROTOCOL.md` | protocol map, call sequence, fault codes, verification status |
| `README.md` | user-facing docs |
| `docs/superpowers/specs/` | design docs, including the GUI + privileged service design |
| `docs/superpowers/plans/` | implementation plans, including phase 1 package refactor |
| `src/xmlrpc-client/` | decompiled Talk2M SDK — the interfaces under `xmlrpc/*/` *are* the API docs |
| `src/ecatcher/` | decompiled eCatcher app; `Model.login`, `ConnectionController`, `OpenVpnManager`, `gui/workers/StartConnectionWorker` hold the real flow |

`src/` is gitignored and may be absent on a fresh clone; see README for how to regenerate it with CFR
from a Windows eCatcher install.

## Conventions

- Python 3.9+. Everything shipped today is standard library only; the dependency boundary is the next bullet.
- One package, not one file. `catchfree/` holds the client; `catchfree.py` is the executable
  entry point. The privileged process stays standard-library only and ships as readable
  source — no third-party code runs as root. Third-party dependencies are allowed only in the
  unprivileged GUI (`catchfree/gui/`). The CLI stays stdlib-only so it can ship as a single zipapp.
- **GUI dependencies live in their own venv, never the system interpreter**: `sudo apt install
  gir1.2-webkit2-4.1` (system package, GTK WebKit runtime pywebview drives), then
  `python3 -m venv --system-site-packages .venv-gui && .venv-gui/bin/pip install -r
  requirements-gui.txt`. `--system-site-packages` is required — PyGObject comes from apt, not pip, and
  has to be visible inside the venv. `catchfree gui --check` reports which of the two is missing
  without needing either installed to run.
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
planning, fault translation, the connect state machine, dump redaction. It never calls Talk2M. Live
calls are still the only proof the protocol matches, so run `list` after touching transport or login.

`tests/js/` is the web layer's own suite: `tests/js/dom.js` is a hand-cut DOM (no npm, no jsdom, no
`package.json`) and `harness.js` runs the real `index.html` plus whatever scripts that file itself
references, in a `node:vm` context, with a fake clock and a bridge whose `snapshot()` can be held
open — which is how the daemon really behaves during a connect. `tests/js/bridge.test.js` covers the
bridge handover specifically: that the fixture cannot load without `?mock=1`, that a bridge
pywebview publishes late is still adopted, and that fake data always carries its topbar marker (see
trap 8). `tests/test_js_frontend.py` runs the lot from the Python suite too, and skips cleanly when
`node` is absent.

Reviewing the GUI in a browser needs the opt-in, or the page correctly comes up with no bridge and
waits:

```bash
chromium --user-data-dir=$(mktemp -d) 'file:///…/catchfree/gui/web/index.html?mock=1'
```

`CATCHFREE_BACKEND=fake` runs any command against canned data, with no account and no network.

## Open work

See "Not built yet" in README: stunnel/443 fallback, multi-device sessions. Also outstanding and
non-technical: getting HMS's written OK for third-party client use.

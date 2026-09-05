# catchfree GUI + service — design

Date: 2026-09-04
Status: approved, not yet implemented

## Problem

The CLI works end to end, but it needs `sudo` for every tunnel and gives no way to see what a
tunnel is doing while it runs. HMS ships no eCatcher for Linux, so on Linux there is no
GUI at all; on Windows eCatcher exists and is the incumbent.

We want a desktop application that opens Talk2M tunnels, plus a CLI that keeps working from scripts.
Linux is the primary target. Windows is a later phase, because eCatcher already covers it there.

## Constraints that shape the design

- **`dev tap` is not negotiable.** eCatcher hardcodes layer 2 and the Talk2M server pushes an L2
  config, so there is no tun fallback. Linux and Windows do tap; macOS has had no tap device since
  the macOS 11 kext ban, so macOS is out of scope for `connect` and therefore out of scope entirely.
- **`connect` needs root** — tap device creation and route-table writes.
- **`connectDevice` is exclusive per Talk2M user.** Connecting device B disconnects device A for that
  user. v1 therefore supports one active connection; the design must not preclude N later.
- **Two concurrent logins as the same user is unexplored.** The account has a session quota and we
  have never tested what a second `startAndGetInfoWithSecondStep` does to the first token. The design
  must avoid finding out against a production account.
- **The protocol layer is the asset.** It is Python, it is reverse-engineered, and it must not be
  reimplemented in a second language.

## Architecture

```
┌─ user session ────────────────┐      ┌─ root ──────────────────────┐
│  catchfree gui   (frozen binary) │      │  catchfreed  (stdlib python)   │
│  catchfree cli   (zipapp / .py)  │◄────►│    Talk2M XML-RPC session   │
│        │                      │ unix │    openvpn (dev tap)        │
│        └─ Backend interface ──┘ sock │    ip route                 │
└───────────────────────────────┘      └─────────────────────────────┘
```

A privileged long-lived service owns tunnels; unprivileged front-ends drive it over a Unix socket.

Both front-ends program against one `Backend` interface with three implementations:

- **`ServiceBackend`** — RPC over `/run/catchfree/sock`. The normal path.
- **`DirectBackend`** — everything in-process, as `connect` behaves today. Used where no service is
  installed; requires root. This preserves the "scp one file to a server and run it" workflow.
- **`FakeBackend`** — canned fleet and a simulated tunnel, so the GUI can be built, demoed and tested
  without touching production Talk2M.

### Two decisions worth their cost

**One Talk2M session, not two.** The service owns the token. When a service is reachable, every
front-end call including `list` and `dump` proxies through it rather than logging in separately; only
`DirectBackend` logs in on its own, and it exists precisely where no service is running. This is the
reason the service holds the whole session rather than just the tunnel: a second concurrent login on
the same account is an untested risk against a production quota.

**The privileged process stays stdlib-only.** `catchfreed` imports nothing outside the standard library,
is shipped as readable source rather than frozen, and is auditable in place. pywebview and PyInstaller
exist only in the unprivileged GUI. Nothing from PyPI ever executes as root.

### Layout

The client is a small package. Modules stay narrow enough to hold in context whole.

| path | responsibility | deps |
|---|---|---|
| `catchfree/protocol.py` | XML-RPC client, `REMOTE_CLASSES`, fault mapping | stdlib |
| `catchfree/vpn.py` | ovpn config generation, openvpn process, tap, routes | stdlib |
| `catchfree/session.py` | connect state machine and teardown | stdlib |
| `catchfree/daemon.py` | socket server, connection state, event stream | stdlib |
| `catchfree/backend.py` | `Backend` interface + Service/Direct/Fake | stdlib |
| `catchfree/cli.py` | `list`, `dump`, `connect`, `status`, `gui` | stdlib |
| `catchfree/errors.py` | fault code → human message | stdlib |
| `catchfree/gui/app.py` | pywebview window, JS bridge | pywebview |
| `catchfree/gui/web/` | `index.html`, `app.js`, `style.css` — no npm, no build step | — |
| `catchfree.py` | executable entry point that execs the CLI | stdlib |

`catchfree.pyz`, a zipapp build of the CLI, preserves the one-stdlib-file property used on servers today.

## The service

### Transport and authorization

`AF_UNIX` stream socket at `/run/catchfree/sock`, mode `0660`, owned by group `catchfree`. Group membership
is the authorization boundary and the kernel enforces it before a byte is read. The service also reads
`SO_PEERCRED` to record which uid owns a connection, so `status` can report who holds the tunnel and a
second user gets an explicit refusal rather than a confusing failure.

systemd unit `catchfreed.service`, `Type=notify`, `After=network-online.target`, `RuntimeDirectory=catchfree`
with `RuntimeDirectoryMode=0750` so systemd owns the directory's lifecycle and the certificate
subdirectories vanish on stop or crash. No socket activation — the service must persist across client
restarts regardless.

### Wire format

Newline-delimited JSON, one request per line:

```
→ {"id":1,"method":"connect","params":{"deviceId":4211}}
← {"id":1,"ok":true,"result":{...}}
← {"id":1,"ok":false,"error":{"code":"...","message":"...","hint":"..."}}
```

After `subscribe`, unsolicited `{"event":...}` frames stream on the same connection.
`socketserver.ThreadingUnixStreamServer`; no framing cleverness.

Methods: `hello`, `login`, `fleet`, `connect`, `disconnect`, `status`, `logs`, `subscribe`, `logout`.

### State machine

`IDLE → AUTHENTICATING → AUTHENTICATED → CONNECTING → CONNECTED → DISCONNECTING`

Every transition emits an event. The GUI's status card and the CLI's `--wait` both consume that one
stream, so there is a single source of truth for progress.

### Connection lifecycle

```
login(creds) ─┬─► {"status":"ok", fleet}
              └─► {"status":"two_step_required", phoneTail, attemptsLeft}
                       └─ login(creds + smsCode) ──► ok
connect(deviceId)
   getVpnServerEndPointInfo → prefer UDP, else TCP
   write ca/cert/key 0600 into /run/catchfree/<id>/
   spawn openvpn, read until "Initialization Sequence Completed"
   poll getUserConnectionInfo every 250ms until connectionStatus == 3 (240 tries, per eCatcher)
   connectDevice → vpnIp
   route add <lanIp>/<subnetMask> via <vpnIp>
disconnect │ SIGTERM
   remove every installed route → disconnectDevice → closeUserTunnel → kill openvpn
   → shred certdir → Session.stop
```

This is `PROTOCOL.md` §3 unchanged; the service is where it now lives.

A front-end disconnecting from the socket does **not** tear the tunnel down — that is the point of the
service, and it is what makes an unattended or long-running tunnel possible. The session survives with
its credentials in memory; it ends on explicit `disconnect`, on service stop, or after an idle timeout
of 30 minutes with no tunnel and no connected client. A session with a live tunnel never times out.

### Credential handling

Credentials arrive in `login` params, live in service memory for the life of the session, and are
dropped on logout or idle timeout. Never in argv, never in the event log, never written to disk by the
service. The event stream is filtered against the certificate material and the password inside the
service, before anything leaves the process — so a front-end cannot leak the `pvk` even in error.

### Error handling

Three classes, surfaced differently:

- **API faults** — mapped from the codes in `PROTOCOL.md` to plain sentences. `1051` becomes "Session
  expired, log in again". `MaximumNumberOfConnectedUserReached` becomes "Another session is already
  connected as this user", which is the failure the team will actually hit given per-user exclusivity.
- **Tunnel faults** — openvpn missing, tap unavailable, TLS handshake failure, exit before init.
  Matched from openvpn's own output, reported with an explanation and the raw lines behind a
  disclosure, never the raw lines instead of an explanation.
- **Route conflicts** — before `route add`, the Ewon's LAN is compared against the host's existing
  routes. On overlap, fall back to host routes for the Ewon plus its known LAN devices, exactly as
  eCatcher does (`PROTOCOL.md` §3.7), and say so in the UI. This is the one case where silently doing
  the obvious thing would break the user's own network.

## The GUI

Layout is adaptive, not connection-first. When idle the status card collapses to a single line, so
the fleet search is the front door; in every other state (connecting, connected, conflict, failed) the
card expands and becomes the headline. Three surfaces, no navigation chrome — login, main window,
settings sheet.

> 2026-09-05: layout revised from connection-first to adaptive; a ~280-device fleet makes search the
> right front door when idle. Connection-first was decided when the fleet was assumed small; it is
> not. A later session must not read the old "connection-first" sentence above and revert this — the
> adaptive rule is the design, on purpose.

### Startup

The GUI uses `ServiceBackend` only; it never runs `DirectBackend`, because that would mean a webview
process running as root. On launch it calls `status`:

- **Tunnel already up** — render the connected card immediately and skip login entirely. Closing and
  reopening the window while connected must be a non-event.
- **Session alive, no tunnel** — go straight to the fleet, still no login.
- **Idle service** — show the login screen.
- **No socket, or permission denied** — a blocking screen naming the cause and the fix: the service
  is not running (`systemctl start catchfreed`), or this user is not in the `catchfree` group. Never a
  generic connection error, and never a silent fallback to something privileged.

### Main window

A status card at the top, a searchable fleet table below, a log disclosure at the bottom. The card is
the hero element and has five states:

1. **Not connected** — dashed empty state naming the account, user and device count.
2. **Connecting** — a staged checklist of five named steps that tick off: endpoint chosen, tunnel up,
   Talk2M sees the tunnel, device connected, LAN routed. Connecting takes 5–20s and can stall at any
   step; showing which one is the difference between "it's broken" and "Talk2M hasn't seen my tunnel
   yet". The service already emits these transitions, so this costs nothing.
3. **Connected** — device, uptime, route, interface, one Disconnect button.
4. **Connected with route conflict** — amber, naming the overlap and listing the host routes used
   instead.
5. **Failed** — the translated fault, what to do about it, a Retry button, and the raw fault name in
   small text for searching.

Clicking a fleet row expands its detail inline. State arrives from the service's event stream, so the
UI never polls and holds no protocol logic: a `render(state)` function over the §2 state machine.

### Login

Account, user, password, remember. On `two_step_required` the form swaps to a code field showing the
phone tail and remaining attempts, with a button mapping to `sendSmsToPrimaryPhone`.

The account does not use 2FA today, so this path is built but not relied on: it exists so that enabling
2FA later produces a code prompt rather than an unexplained login failure.

`rememberThisComputer` is deliberately not offered in v1. It requires synthesising the
`clientIdentification` fingerprint (`V1//savedClientId//MAC//user//volumeId`) into an account's
trusted-device list, which is a larger decision than a checkbox — and with 2FA unused, it currently
buys nothing.

### Credentials at rest

Account and username in `~/.config/catchfree/config.json`. The password, when remembered, goes to the
desktop keyring via `secret-tool` where present, otherwise to `~/.catchfree.json` at `0600` with the
warning the CLI already prints. Existing `~/.catchfree.json` and `CATCHFREE_*` env vars keep working
unchanged and are read as defaults, so a box already set up for the CLI needs no migration.

### Log pane

The service's ring buffer, unified: state transitions and raw openvpn lines, with filter chips and a
copy button producing a paste-ready report.

> 2026-09-05: the three-way `api / session / openvpn` filter chip could not be built as specced.
> `session.Event` (`catchfree/session.py`) carries `step`, `status`, `message`, `detail` — no source
> field — so the log stream only distinguishes two buckets in practice: `step == "log"` is openvpn's
> own stdout, forwarded verbatim, and everything else is a session-machine transition. There is no
> third value in the data an "API" chip could filter on, so it was dropped rather than shipped
> matching nothing; `catchfree/gui/web/app.js` documents this at the function that buckets log rows.

### Settings

openvpn binary path, protocol preference (UDP / TCP / auto), API host and client revision overrides
(the `CATCHFREE_SERVER` and `CATCHFREE_REVISION` escape hatches, exposed because HMS moves things), and log
verbosity.

### Visual direction

The bar is "slick", and the way to hit it here is restraint plus motion, not decoration.

- **Dark-first**, with a light theme following the desktop preference. Industrial tooling is used in
  workshops and on laptops in the field; dark is the default for a reason.
- **Two type families only:** the system UI stack for prose and controls, a monospace for everything
  that is an address, interface, route or fault name. Network data reads as data.
- **Colour carries state and nothing else.** Green connected, amber degraded or in progress, red
  failed, otherwise greys. No accent colour used decoratively, so a coloured pixel always means
  something.
- **Motion on transitions only** — the checklist ticking, the card changing state, rows expanding.
  Short, eased, never blocking. No spinners that convey nothing.
- **Generous whitespace and a single column of attention.** No framework defaults: nothing in this
  app should look like Bootstrap or Material.
- Density target: the whole main window legible at 900×600, usable at 1400×900 without stretched
  emptiness.

## Testing

There is no suite today; this work brings one.

- **Unit tests** over the logic that is currently untestable because it is welded to I/O: ovpn config
  generation, endpoint preference, fault → message mapping, route-overlap detection, RPC framing.
- **`FakeBackend`** for GUI development, so phase 3 touches no production account.
- **Live smoke** stays the final word, with `catchfree list` as the canary after any change to transport
  or login, exactly as `CLAUDE.md` requires.

## Packaging

| artifact | contents |
|---|---|
| `catchfree.pyz` | zipapp CLI, stdlib only, single file |
| `catchfree-gui` | PyInstaller binary: pywebview + web assets |
| `.deb` + `install.sh` | `/usr/lib/catchfree/` sources, `catchfreed.service`, `catchfree` group, desktop entry |

The `.deb` ships the service as plain Python source rather than frozen. It is stdlib-only by design so
it needs no bundling, and shipping it readable is the point: what runs as root stays auditable.

## Phases

Each phase is independently verifiable and leaves the tool working, and each gets its own
implementation plan rather than one plan spanning all five.

1. **Refactor.** One file becomes the package; CLI behaviour unchanged; `FakeBackend`; first unit
   tests; `CLAUDE.md` updated. Verified by `catchfree list` against production still working.
2. **Service.** `catchfreed`, socket protocol, state machine, service-aware CLI with direct fallback.
   Verified by connecting to a real Ewon through the service and confirming clean teardown.
3. **GUI.** pywebview shell and the screens above, built against `FakeBackend`; live-verified once at
   the end.
4. **Packaging.** zipapp, PyInstaller, `.deb`, systemd unit, desktop entry.
5. **Windows.** Deferred; the interfaces are designed for it but nothing blocks on it. Two options,
   and the second is probably the right one:

   a. *Our own service* — named pipe with a restrictive DACL, service registration, installer.
      Symmetric with Linux, standalone, but it is the largest single chunk of Windows work and it
      means shipping a TAP driver.

   b. *Drive eCatcher's `Talk2mVpnService`* — it already runs as SYSTEM, already owns the
      `Talk2m-eCatcher` TAP adapter, already spawns and manages openvpn, and already has stunnel for
      the NAP/443 fallback we have never implemented. `OpenVpnManager.java` shows the whole
      interface: a loopback TCP socket whose port is read as a URI from
      `<install>/conf/portused.txt`, a version handshake, then `start`, `shutdown`, `route add|del`,
      `route broadcast on|off`, `route postconnect`. Speaking it means **no privileged code of ours
      on Windows at all** — stronger than the Linux rule that our privileged process merely avoids
      third-party imports.

   Option (b)'s costs, all real:
   - **It requires eCatcher to be installed.** Defensible on Windows specifically, where eCatcher is
     the incumbent and our value-add is the CLI it does not have — but catchfree stops being
     standalone there.
   - **Contention.** One adapter, one openvpn. Commanding the service while a colleague has eCatcher
     connected either fails or knocks them off. `warn_if_adapter_busy` already anticipates this.
   - **A second undocumented surface to track.** The XML-RPC layer has `list` as its canary; this
     protocol would need its own, and the version handshake means an eCatcher update can break it.
   - **No authentication on that socket** — any local user can drive it, and the proxy password is
     passed in clear text within the `start` command. HMS's model, inherited rather than chosen.

   Neither option helps Linux, so this does not affect phase 2.

## Rule changes this work makes to CLAUDE.md

`CLAUDE.md` currently says "Keep it one file. It is a tool, not a package." That rule is superseded in
phase 1 and becomes:

> One package, not one file. The privileged process (`catchfreed`) stays standard-library only and is
> shipped as readable source — no third-party code runs as root. Third-party dependencies are
> permitted only in the unprivileged GUI. The CLI stays stdlib-only so it can ship as a single zipapp.

The reasoning is recorded here so a later session does not undo it.

## Out of scope

- macOS — no tap device exists there.
- Multiple simultaneous device connections — needs one Talk2M user per device; the architecture
  allows it, v1 does not implement it.
- NAP/stunnel (443) fallback — still outstanding from the existing roadmap, unchanged by this work.
- eCatcher parity browsing (pools, users, roles, credit, firmware). `dump` still collects it.
- `rememberThisComputer` / trusted-device registration — the account does not use 2FA today.

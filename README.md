# catchfree

A Talk2M VPN client for Linux, reimplementing what HMS's **eCatcher** does on Windows: a scriptable
CLI, a privileged service that holds the tunnel, a browser UI and a KDE tray/fleet window, all on top
of stock OpenVPN.

```mermaid
flowchart LR
    you([🧑‍🔧 You / a script])

    subgraph user["Your user — unprivileged"]
        direction TB
        cli["⌨️ catchfree CLI"]
        web["🌐 Web UI<br/>loopback HTTP + your browser"]
        gui["🖥️ KDE tray + fleet window<br/>PyQt6"]
    end

    subgraph root["root — standard library only"]
        daemon["🛡️ catchfreed<br/>session · tunnel · idle reaper"]
        ovpn["🔒 openvpn<br/>dev tap"]
    end

    subgraph talk2m["Talk2M cloud"]
        api["☁️ client.api.talk2m.com<br/>XML-RPC over HTTPS"]
        vpn["🔀 client.vpnNN.talk2m.com<br/>OpenVPN server"]
    end

    subgraph site["Customer site"]
        ewon["📟 Ewon"]
        lan["🏭 Machine LAN<br/>PLCs · HMIs · drives"]
    end

    you --> cli & web & gui
    cli & web & gui -- "JSON over a Unix socket<br/>password & key never leave" --> daemon
    daemon -- "login · fleet · connectDevice" --> api
    daemon -- "spawns, watches" --> ovpn
    ovpn == "UDP 1194 / TCP" ==> vpn
    vpn == "VPN" ==> ewon
    ewon --- lan

    classDef front fill:#e8f1fb,stroke:#3b7dd8,color:#0b2545
    classDef priv fill:#fdecea,stroke:#c0392b,color:#4a0e0e
    classDef cloud fill:#eef7ee,stroke:#2e8b57,color:#0f3d24
    classDef field fill:#fff6e0,stroke:#d4a017,color:#4a3600
    class cli,web,gui front
    class daemon,ovpn priv
    class api,vpn cloud
    class ewon,lan field
```

HMS ships no eCatcher for Linux and no way to open a tunnel from a script: eCatcher is GUI-only with
no CLI, and the documented APIs (M2Web, DataMailbox) are HTTP-level and cannot give IP access to a
machine LAN. The tunnel underneath eCatcher is, however, stock OpenVPN — the Windows service, the TAP
driver and the Java GUI are not load-bearing. Once you can log in to Talk2M's XML-RPC API and receive
the client certificate, any host with `openvpn` is a full eCatcher.

Status: **working end to end.** Login, fleet enumeration, tunnel establishment, device connection and
LAN routing all verified against production Talk2M from Linux and from Windows (2026-09-04).

## Contents

[Requirements](#requirements) · [Quick start](#quick-start) · [Usage](#usage) ·
[Running as a service](#running-as-a-service) · [Upgrading](#upgrading) ·
[Web UI](#web-ui) · [Desktop front end](#desktop-front-end) · [Architecture](#architecture) ·
[Development](#development) · [Operational notes](#operational-notes) · [Not built yet](#not-built-yet) ·
[License](#license)

## Requirements

- Python 3.9+ (stdlib only — no pip install)
- `openvpn` with tap support, and `iproute2` (`ip`)
- root for `connect` (tap device + routes); `list` and `dump` need no privileges
- A Talk2M account. **Use a dedicated user for automation** — see Operational notes.
- Optional: PyQt6 (`python3-pyqt6`) for the desktop front end; [mise](https://mise.jdx.dev) for the
  `mise run …` shortcuts. Neither is needed for anything else.

## Quick start

```bash
git clone git@github.com:bduc/catchfree.git && cd catchfree
./catchfree.py --backend fake list          # try it with canned data: no account, no network

printf '{"account": "%s", "user": "%s", "password": "%s"}\n' ACCOUNT USER PASSWORD > ~/.catchfree.json
chmod 600 ~/.catchfree.json
./catchfree.py list                         # your real fleet
sudo -E ./catchfree.py connect MACHINE-042  # a tunnel, in this terminal; Ctrl-C tears it down
```

For everyday use, install the service once (see [Running as a service](#running-as-a-service)):
after that `connect` needs no sudo, and the tunnel outlives the terminal.

## Usage

```bash
export CATCHFREE_ACCOUNT=YourAccount CATCHFREE_USER=automation CATCHFREE_PASSWORD=...
# or write ~/.catchfree.json: {"account": "...", "user": "...", "password": "..."}
# then: chmod 600 ~/.catchfree.json

./catchfree.py list                        # fleet: id, name, vpn ip, lan, status, last seen
./catchfree.py status                      # show the current connection, if any
./catchfree.py dump -o catchfree.json         # everything the API exposes, as JSON
./catchfree.py dump --full                 # + per-device endpoint/application/measure calls
sudo -E ./catchfree.py connect "MACHINE-042"   # tunnel; Ctrl-C tears it down cleanly
./catchfree.py --backend fake list         # canned data, no account needed
```

### Putting `catchfree` on PATH

```bash
mise run link      # ~/.local/bin/catchfree -> this checkout's catchfree.py
mise run unlink    # take it away again
```

No sudo, no install step, and no wrapper script: it is a **symlink** to `catchfree.py`, so `catchfree`
and `./catchfree.py` are the same file rather than two things that have to be kept saying the same
thing. Python resolves the symlink when it works out where the package is, so it runs from any
directory. `BINDIR=/usr/local/bin sudo -E mise run link` puts it somewhere system-wide instead —
worth doing if you want `sudo catchfree connect` with `--backend direct`, because `sudo` drops
`~/.local/bin` from `PATH`. Neither task will overwrite or delete a `catchfree` that is not this one.

Because it points at the checkout, `catchfree` changes as you edit. **`catchfreed` does not** — it
runs the installed copy under `/usr/lib/catchfree` until `mise run deploy`, so the two can disagree.
That is the same trap as Upgrading, below, and the client detects it: when the daemon is missing
something the client expects, every command prints a `warning:` naming what is missing and how to fix
it, and the web UI shows it as a band under the topbar.

`connect` accepts a device name or id. It opens the tunnel, waits until Talk2M reports the user
tunnel online, connects the device, and routes the Ewon's LAN subnet via the device's VPN IP. If that
subnet overlaps a network the host is already on (typical laptop LAN, `192.168.1.0/24` and friends),
it falls back to host routes for the Ewon plus its known LAN devices instead, the same fallback
eCatcher uses (see PROTOCOL.md §3 step 7) -- so `ip route` will show one `/32` per host rather than
the Ewon's subnet, depending on what network you're running from. Once the tunnel is up, `connect`
prints exactly one line to stdout, flushed immediately, of the form
`connected <device name> <gateway ip> <interface>` -- everything else goes to stderr, so a script can
block on that line to know when the tunnel is ready without scraping narration.

Through a running service, `connect` returns right after that line: the daemon holds the tunnel and
outlives the command, so there is nothing left to wait for, and blocking would just tie up a terminal.
That makes the obvious script work:

```bash
catchfree connect MACHINE-042
ssh 192.168.77.5
catchfree disconnect
```

Pass `--wait` to get the old attached behaviour back — stream events and hold the terminal until
Ctrl-C, which then tears the tunnel down (removes the route, disconnects the device, closes the user
tunnel). `--backend direct` stays attached regardless of `--wait`: there the process itself is the
tunnel, so once it exits there is nothing left to return to.

### The per-device log

Talk2M keeps a logbook per device — the account's own record of what was done at a site, shared with
everyone on the account and with eCatcher.

```bash
catchfree log MACHINE-042            # recent lines, on stdout so it pipes
catchfree log MACHINE-042 --limit 5
catchfree log --categories           # the categories this account defines
catchfree disconnect --note "replaced the PLC battery"
catchfree disconnect --note "checked the seals" --category USERLOG
```

`--note` is the only thing in catchfree that writes to your Talk2M account, and it is the eCatcher
behaviour it mirrors: a note when a session ends. It happens only when you pass `--note`; a plain
`catchfree disconnect` writes nothing, and an empty or whitespace-only note writes nothing either.
The note goes to the device you were connected to, after the tunnel is down. **A line cannot be
deleted or edited afterwards** — the API offers no way to — and everyone on the account can read it.

If the note fails to post (these calls are role-gated, so a non-admin user may simply be refused),
the disconnect still happened and is reported as such; the warning names both facts and echoes the
text back so it is not lost.

Two-factor accounts: `--send-sms` requests a code, then pass it with `--sms-code`. Unattended use
needs a user without 2FA.

`python3 -m catchfree <command>` and `./catchfree.py <command>` are the same program.
Set `CATCHFREE_BACKEND=fake` (or pass `--backend fake`) to run against canned data — useful for trying
the commands out without an account.

## Running as a service

`connect` needs root, because it creates a tap device and writes the route table. Rather than
running the whole client as root, install the service and let it hold the tunnel:

```bash
sudo groupadd -f catchfree
sudo usermod -aG catchfree "$USER"        # log out and back in for this to take effect
# There is no pip install: the unit runs `python3 -m catchfree.daemon` with an
# explicit WorkingDirectory and PYTHONPATH, so the package has to actually be
# at that path first.
sudo install -d /usr/lib/catchfree
sudo cp -r catchfree /usr/lib/catchfree/
sudo install -m644 packaging/catchfreed.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now catchfreed

# The client is the same package, so give it a name on PATH. Without this there
# is no `catchfree` command -- only ./catchfree.py from the checkout.
sudo tee /usr/local/bin/catchfree >/dev/null <<'SH'
#!/bin/sh
exec env PYTHONPATH=/usr/lib/catchfree /usr/bin/python3 -m catchfree "$@"
SH
sudo chmod +x /usr/local/bin/catchfree
```

Without that last step there is no `catchfree` on your PATH: run `./catchfree.py <command>` from the
checkout, or `python3 -m catchfree <command>`, which are the same program.

After that `catchfree connect <device>` works as an ordinary user, and the tunnel outlives the
command that started it — closing the terminal does not drop it, and neither does running another
`catchfree` command in a second terminal: every command releases its own use of the service on exit,
but only `catchfree logout` (or `systemctl stop catchfreed`) ends the Talk2M session itself.
`catchfree disconnect` drops the tunnel and leaves the session (and the daemon) running; `catchfree
logout` ends the session, dropping any tunnel it was holding along with it.

`--backend` picks explicitly: `auto` (prefer the service, fall back to running the tunnel in-process),
`service`, `direct`, or `fake` for canned data. `CATCHFREE_BACKEND` sets it for scripts.

## Upgrading

The daemon runs from the installed copy at `/usr/lib/catchfree/`, not from this checkout. Pulling a
newer `catchfree` (or `git pull`-ing this repo) changes the client immediately, but changes nothing
about `catchfreed` until that copy is refreshed and the service is restarted:

```bash
sudo rm -rf /usr/lib/catchfree/catchfree   # replace the package, do not merge into it
sudo cp -r catchfree /usr/lib/catchfree/
sudo systemctl restart catchfreed          # drops any tunnel it is currently holding
```

The `rm -rf` is not tidiness. `cp -r` only ever *adds*: a module you deleted here stays behind in the
installed tree forever, and a stale one there is worse than a missing one because it still imports.
Renaming `catchfree/gui` to `catchfree/web` left exactly that behind. Removing it first is safe while
`catchfreed` is running — the process holds its files by inode, not by path, and it is restarted on
the next line anyway.

`mise run deploy` does all three steps, plus a refusal if a tunnel is currently up (override with
`FORCE=1`) and a diff against the checkout afterwards to confirm the copy actually took.

Forgetting this step used to fail silently or confusingly — `catchfree status --stats` answering
`error: unknown method 'stats' (code None)`, or `catchfree list` showing every device with an empty
`last seen` column, because the running daemon predated the field. Both were really the same fact: the
daemon was behind. The client now detects this itself — every command against a `ServiceBackend` checks
the daemon's own `hello()` for a method or a fleet-row field this client knows about that the daemon
does not, and a bare version mismatch between them — and prints a `warning:` naming what is missing and
the fix above, without refusing the command. The web UI shows the same thing as a band under its topbar.

Methods and versions only catch a daemon that is behind in *shape*, though, and most edits are not.
A behaviour fix adds no method, changes no fleet key and does not touch `__version__`, so all three
checks agree while the two are running different code — which described nearly every deploy. So
`hello()` also reports a **build fingerprint**: a digest of the `.py` files the daemon actually
imported, compared against the client's own. Different digest, same version ⇒ an edit that has not
been deployed, named as such. It is read once at import and never re-read, deliberately, so that a
daemon whose files were replaced underneath it without a restart reports the code it is *running*
rather than the code on disk — the moment that distinction matters most.

Two cases it deliberately stays quiet for, because neither is evidence: a daemon too old to report a
fingerprint at all, and a package the client could not read. And a service *newer* than the client is
now said to be newer — that used to be reported as "older", with a reinstall command that would have
downgraded it.

## Connection statistics

`catchfree status --stats` adds traffic, rates and latency to the plain `status` output: bytes and
current rate in each direction (read from `/sys/class/net/<if>/statistics`, so nothing extra has to run
inside openvpn), plus round-trip time and packet loss to the Ewon (one `ping`). A rate needs two
samples to compute, so a single one-shot invocation always shows `-` for `rxRate`/`txRate` — that first
call establishes the baseline, it doesn't yet have a rate to report. `--stats` only adds output when a
tunnel is up; on an idle connection `status --stats` prints the same single `idle` line as plain
`status`.

## Web UI

An optional front end for the same protocol client, served over a loopback HTTP socket and opened in
your own browser. It talks to `catchfreed` over the same Unix socket the CLI uses and never runs
privileged itself — no service, no tunnel. There is nothing to install: it is `http.server` and the
browser you already have.

```bash
catchfree web                 # binds 127.0.0.1 on a free port, opens your browser, backgrounds
catchfree web --no-browser    # same, but print the URL instead of opening a browser
catchfree web --foreground    # stay attached; Ctrl-C stops it (for a headless box, a script, a log)
catchfree web --open          # open a browser at the already-running one; never starts one
catchfree web --stop          # stop it, however it was started
```

The URL it prints carries a one-time key for that run (`?t=…`). The page reads it, removes it from
the address bar, and sends it in a request header on every call; nothing else on the machine's
network can reach the server, no other web page can drive it, and the key is never written to disk.

By default `catchfree web` backgrounds: it prints the URL and returns you to the shell, and keeps
serving until `catchfree web --stop` — closing every tab does not stop it, so `--open` always has
something to open a browser at later. `--foreground` is the attached shape instead: it stays in your
terminal, and closing the last tab or hitting Ctrl-C stops it, same as it always has. Only one server
runs at a time, attached or not — a second `catchfree web` while one is already up (of either shape)
is refused, naming the one that is running and how to stop it.

Over SSH, forward the **same** port on both sides — `ssh -L PORT:127.0.0.1:PORT host` — and open the
printed URL unchanged: the server checks that the `Host` header names the address and port it is
serving (that is what stops a hostile page from reaching it by pointing a DNS name at 127.0.0.1), so
a forward that renumbers the port is refused with a 421.

Since the web UI is `ServiceBackend`-only, it needs `catchfreed` running and the invoking user in the
`catchfree` group — see "Running as a service" above; the web UI launched with no service reachable
shows a blocking screen naming the cause and the fix rather than a generic connection error.
`catchfree web --backend fake` opens the same app against canned data, with a permanent "fake data"
marker in the topbar.

## Desktop front end

`catchfree gui` is a native KDE application: a system tray icon, and a fleet window.

The **tray icon** carries the connection's state in one glance — green connected, amber connecting or
degraded, grey idle, red failed — and its menu has the current device with its uptime and throughput,
Disconnect, a short list of recent sites, the fleet window, a way into the web UI, and Quit.

The **fleet window** is the whole account in one sortable, searchable table: status, name, serial,
description, LAN, last seen, who has it open, and firmware with a marker on anything waiting for a
security update. Search matches name, description, serial and LAN; the four filters are All, Online,
Offline and Connected, and they combine with the search rather than replacing it. Above the table is
the connection itself: the five-step checklist while connecting, then the live gateway, interface,
routes, throughput and latency, two sixty-second traffic graphs (one per direction, each labelled
with its own peak, drawn in grey because colour here means state and a rate does not), and
Disconnect. A left click on the tray icon raises it, and closing it leaves the application running
in the panel.

Under the table, on a splitter you can drag (and a `Logs` button, or Ctrl+L, that puts it away), are
two panes that are deliberately two different things:

- **History** — Talk2M's own permanent logbook for the *selected* site, newest first: status changes,
  who connected and when, and the notes people left after a repair. Fetched only for the row you
  stop on, never for the fleet. If your Talk2M user is not allowed to read it, the pane says so
  instead of pretending the site has no history.
- **Session log** — what this client is doing right now: the connect steps, and every line openvpn
  writes. `All / Session / OpenVPN` picks which.

Like the web UI it is `ServiceBackend`-only and never runs privileged; unlike it, it needs a desktop.

```bash
catchfree gui             # the tray icon and the fleet window, backgrounded; returns you to the shell
catchfree gui --foreground  # stay attached; Ctrl-C stops it
catchfree gui --open      # raise the window of the already-running gui; never starts one
catchfree gui --stop      # quit it, however it was started
catchfree gui --check     # report whether it can run here, and exit; opens nothing
```

Same vocabulary as the web UI, for the same reason: by default `gui` backgrounds and hands the shell
back once the icon and window are up, and only `--foreground` stays attached with Ctrl-C as the way
out. `--open` asks a running gui to raise its window rather than starting a second one — under
Wayland that is a request, not a guarantee (see "Desktop front end" below on `activateWindow()`), so
on a strict compositor the window may come up without taking focus rather than being silently
ignored. `--stop` works the same way against either shape, from any terminal.

It needs PyQt6 (`sudo apt install python3-pyqt6`) — the only third-party dependency this project
has, used by nothing outside `catchfree/desktop/`. **Its absence is not an error anywhere else**:
every other subcommand, `catchfree web` included, works on a box with no Qt, no display and no
desktop packages at all, and `catchfree gui` there prints one line naming what is missing and the
command that fixes it. `--check` is what to run, and paste, when it will not start:

```
PyQt6         6.9.1 (Qt 6.9.2)
display       wayland
window icon   none (painted tray icon unaffected)
              optional; to use one, put a file at:
              /home/you/.config/catchfree/icons/ecatcher.png
              /home/you/.config/catchfree/icons/ecatcher.ico
              /home/you/.config/catchfree/icons/ecatcher.svg
system tray   available
```

### A window icon of your own

The fleet window, the disconnect-note dialog and the taskbar entry will wear any icon you put at
`~/.config/catchfree/icons/ecatcher.png` (`.ico` and `.svg` also work, tried in that order, and
`$CATCHFREE_ICON` overrides the lot). Most people who want this want eCatcher's own icon, so the
thing on the panel looks like the thing it replaces. It is not shipped and never will be — that
artwork is HMS's, and this project keeps HMS material local and out of git, the same as `src/`. Lift
it out of your own eCatcher install:

```bash
unzip -o eCatcher.jar 'biz/ewon/talk2m/ecatcherPro/Localization/*' -d /tmp/ec
grep -i '^main' /tmp/ec/biz/ewon/talk2m/ecatcherPro/Localization/icons.properties  # which file is it
mkdir -p ~/.config/catchfree/icons && cp /tmp/ec/<that file> ~/.config/catchfree/icons/ecatcher.png
catchfree gui --check      # names the file it found, or says why it did not
```

**The tray icon is deliberately not configurable.** It carries five session states in shape as well
as colour — 22 pixels in the corner of a screen is unreadable to anyone who cannot separate green
from red — so a static image there would trade a working indicator for a logo. A title bar has no
state to carry, which is why that is where a picture goes. Configure nothing and nothing changes:
no icon is set at all, exactly as before, and `--check` says so without failing.

A session with no system tray at all — a bare window manager, or a Plasma session with the tray
widget removed — is not an error: the window opens anyway, one line says there is no icon, and Quit
comes from the window itself (its Quit button, or Ctrl+Q).

**Quitting never drops a tunnel.** `catchfreed` holds it, so quitting is exactly like closing a
terminal — the tunnel stays up and `catchfree status` still sees it. Only `disconnect` (from the
menu, the window, the CLI or the web UI) tears one down. Closing the fleet window is not even
quitting: the tray stays, the way a panel application behaves.

## Architecture

### The privilege boundary

Exactly one process is privileged, and it is the only one that ever holds both the Talk2M password
and the OpenVPN private key. Everything a person looks at runs as that person.

```mermaid
flowchart TB
    subgraph fronts["① Front ends — run as you"]
        direction LR
        cli["catchfree CLI<br/><i>cli.py</i>"]
        browser["Browser"] -- "token in a header<br/>Host + Origin checked" --> websrv["Web server<br/><i>web/server.py</i>"]
        tray["Tray + fleet window<br/><i>desktop/</i>"]
    end

    bridge["Bridge — all front-end logic, no transport<br/><i>bridge.py</i>"]
    svc["ServiceBackend<br/><i>service.py</i>"]

    subgraph daemon["② catchfreed — root, stdlib only"]
        direction LR
        rpc["Socket server<br/><i>daemon.py</i>"] --> scrub{{"rpc.scrub<br/>on every frame out"}}
        rpc --> direct["DirectBackend<br/><i>backend.py</i>"]
        direct --> session["ConnectSession<br/><i>session.py</i>"]
        session --> vpnpy["openvpn + routes<br/><i>vpn.py</i>"]
        direct --> proto["Talk2M XML-RPC<br/><i>protocol.py</i>"]
    end

    websrv --> bridge
    tray --> bridge
    bridge --> svc
    cli --> svc
    svc -- "newline-delimited JSON<br/>/run/catchfree/sock · group catchfree" --> rpc

    classDef front fill:#e8f1fb,stroke:#3b7dd8,color:#0b2545
    classDef shared fill:#f3eefb,stroke:#7d4bd8,color:#24134a
    classDef priv fill:#fdecea,stroke:#c0392b,color:#4a0e0e
    class cli,browser,websrv,tray front
    class bridge,svc shared
    class rpc,scrub,direct,session,vpnpy,proto priv
```

| Rule | Why |
|---|---|
| The daemon and everything it imports is **standard library only** | No third-party code runs as root. PyQt6 lives in `catchfree/desktop/` and nowhere else. |
| **`rpc.scrub`** runs on every frame leaving the daemon | Its clients are unprivileged; the password and the certificate's `pvk` never cross the socket. |
| The socket is **group `catchfree`**, mode `0750` | Joining the group is what grants "may open tunnels". |
| The web server takes its token **only in a request header** | Never a cookie, never in an `/api` query string: that is the whole CSRF defence. `Host` must match, foreign `Origin`s are refused, no CORS header is ever sent. |
| An **idle reaper** ends a session after 30 minutes with no tunnel and no activity | A forgotten login does not stay open forever. |
| **Quitting a front end never drops a tunnel** | The daemon owns it; only `disconnect` tears one down. |

### What `connect` does

The five steps below are the same five the CLI narrates, the web UI's checklist shows and the fleet
window ticks off.

```mermaid
sequenceDiagram
    autonumber
    participant You as catchfree connect
    participant D as catchfreed
    participant API as client.api.talk2m.com
    participant O as openvpn
    participant E as Ewon

    Note over D,API: once per session
    D->>API: Session.startAndGetInfoWithSecondStep
    API-->>D: session token + OpenVPN client certificate

    You->>D: connect MACHINE-042
    rect rgb(232, 241, 251)
    Note right of D: endpoint
    D->>API: getVpnServerEndPointInfo(deviceId)
    API-->>D: client.vpnNN.talk2m.com, UDP 1194 / TCP
    end
    rect rgb(253, 236, 234)
    Note right of D: tunnel
    D->>O: start — dev tap, comp-lzo, AES-256-GCM
    O-->>D: tap0 has its address
    end
    rect rgb(238, 247, 238)
    Note right of D: registered
    D->>API: poll until Talk2M sees the user tunnel
    end
    rect rgb(255, 246, 224)
    Note right of D: device
    D->>API: Connection.connectDevice(deviceId)
    API-->>D: the Ewon's VPN address
    end
    rect rgb(243, 238, 251)
    Note right of D: route
    D->>D: ip route add LAN via the Ewon<br/>(or /32 host routes if the LAN overlaps yours)
    end
    D-->>You: connected MACHINE-042 GATEWAY tap0
    You->>E: ssh, a browser, your PLC software…
```

### The code, by layer

```mermaid
flowchart LR
    subgraph L1["Protocol"]
        errors["errors.py<br/>fault → message"]
        protocol["protocol.py<br/>XML-RPC, login"]
    end
    subgraph L2["Tunnel"]
        vpn["vpn.py<br/>ovpn config, routes"]
        sessionpy["session.py<br/>connect state machine"]
        stats["stats.py<br/>counters, ping"]
    end
    subgraph L3["Backends"]
        backend["backend.py<br/>Direct · Fake"]
        service["service.py<br/>over the socket"]
    end
    subgraph L4["Front ends"]
        cli["cli.py"]
        bridge["bridge.py"]
        webdir["web/"]
        desktop["desktop/"]
    end
    L1 --> L2 --> L3 --> L4
```

`FakeBackend` speaks the same interface with canned data, which is how every front end, and the
whole test suite, runs with no account (`--backend fake` / `CATCHFREE_BACKEND=fake`). The full
module-by-module map is the layout table in [CLAUDE.md](CLAUDE.md).

Everything about the protocol — call sequence, types, fault codes, and the traps that cost hours —
is in **[PROTOCOL.md](PROTOCOL.md)**. Read it before changing the client.

## Development

```bash
mise run check       # both suites plus a compile: everything that runs without an account
mise run test        # python3 -m unittest discover -s tests -t . -q   (stdlib, no network, no root)
mise run test:js     # node --test tests/js/*.test.js                  (no npm, no package.json)
mise run canary      # ./catchfree.py list — the one live check; run it after touching transport or login
mise run deploy      # refresh /usr/lib/catchfree and restart catchfreed (see Upgrading)
```

The suites never call Talk2M. The desktop tests run Qt under `QT_QPA_PLATFORM=offscreen` and skip
when PyQt6 is absent; the JS tests skip when `node` is. `tests/README.md` describes what each file
covers. `tools/fleetdemo.py` drives the fleet window against a generated 280-site fleet, offscreen,
for measuring and screenshots.

The one write to a Talk2M account is `disconnect --note`; `tests/test_direct_backend.py` pins the
exact set of API calls the backend makes, so adding another one fails the suite rather than slipping
through review.

## Operational notes

- **Use a dedicated Talk2M user**, scoped to the pools you need, without 2FA. `connectDevice` is
  exclusive per user session: connecting device B implicitly disconnects device A *for that user*, so
  sharing a login with a colleague on eCatcher will knock them off. Parallel access to several Ewons
  needs several Talk2M users.
- **Terms of use.** This is an unsanctioned third-party client. It does nothing destructive and only
  touches your own account, but HMS has not blessed it. Getting that in writing (or an OEM
  arrangement) is still an open item before this carries production weight.
- **Expect breakage.** The protocol is undocumented and HMS moves things — the previous API host was
  decommissioned mid-2025. `list` is a cheap canary to run after any Talk2M or eCatcher release.
- **Never commit credentials.** `~/.catchfree.json` lives outside the repo; `.gitignore` also covers a
  local `.catchfree.json`. `dump` redacts `userCertificate` because it contains the VPN private key.
- **Do not redistribute `src/`.** It is decompiled HMS code, kept locally as the reference for
  interoperability work. It is gitignored deliberately; keep it that way.

## Not built yet

- **NAP/stunnel (443) fallback** for sites where both UDP 1194 and TCP are blocked. eCatcher wraps
  OpenVPN in stunnel there; see `Talk2MClientStunnel.ovpn` and `stunnel.conf` in the eCatcher install.
- **Multi-device access** in one process (needs one Talk2M user per concurrent device).
- **Remembering the window's own geometry, column widths and splitter position** across restarts.
- **Paging further back through a device's logbook.** The History pane shows the most recent entries
  and says when there are older ones behind them; there is no "load more" yet.

## Regenerating the decompiled reference

`src/` is not shipped. To recreate it from an eCatcher installation:

```bash
curl -O https://repo1.maven.org/maven2/org/benf/cfr/0.152/cfr-0.152.jar
java -jar cfr-0.152.jar eCatcher-7.0.3.jar     --outputdir src/ecatcher      --silent true
java -jar cfr-0.152.jar xmlrpc-client-7.0.3.jar --outputdir src/xmlrpc-client --silent true
```

The jars live in `C:\Program Files (x86)\eCatcher-Talk2M\` on a Windows box with eCatcher installed.
`xmlrpc-client` is effectively an unstripped SDK — the interfaces under
`biz/ewon/talk2m/client/xmlrpc/*/` are the API documentation.

## License

Copyright 2026 Bart Duchesne. Licensed under the [Apache License, Version 2.0](LICENSE); see
[NOTICE](NOTICE).

catchfree is independent and not affiliated with or endorsed by HMS Networks. Talk2M, eCatcher and
Ewon are HMS's trademarks, named only to say what this interoperates with. The licence covers this
code, not your use of Talk2M, which HMS's own terms govern.

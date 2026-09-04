# talk2m-connect

A command-line Talk2M VPN client for Linux, reimplementing what HMS's **eCatcher** does on Windows.

HMS ships no eCatcher for Linux and no way to open a tunnel from a script: eCatcher is GUI-only with
no CLI, and the documented APIs (M2Web, DataMailbox) are HTTP-level and cannot give IP access to a
machine LAN. The tunnel underneath eCatcher is, however, stock OpenVPN — the Windows service, the TAP
driver and the Java GUI are not load-bearing. Once you can log in to Talk2M's XML-RPC API and receive
the client certificate, any host with `openvpn` is a full eCatcher.

Status: **working end to end.** Login, fleet enumeration, tunnel establishment, device connection and
LAN routing all verified against production Talk2M from Linux and from Windows (2026-09-04).

## Requirements

- Python 3.9+ (stdlib only — no pip install)
- `openvpn` with tap support, and `iproute2` (`ip`)
- root for `connect` (tap device + routes); `list` and `dump` need no privileges
- A Talk2M account. **Use a dedicated user for automation** — see Operational notes.

## Usage

```bash
export TALK2M_ACCOUNT=YourAccount TALK2M_USER=automation TALK2M_PASSWORD=...
# or write ~/.talk2m.json: {"account": "...", "user": "...", "password": "..."}
# then: chmod 600 ~/.talk2m.json

./talk2m_connect.py list                        # fleet: id, name, vpn ip, lan, status
./talk2m_connect.py status                      # show the current connection, if any
./talk2m_connect.py dump -o talk2m.json         # everything the API exposes, as JSON
./talk2m_connect.py dump --full                 # + per-device endpoint/application/measure calls
sudo -E ./talk2m_connect.py connect "MACHINE-042"   # tunnel; Ctrl-C tears it down cleanly
./talk2m_connect.py --backend fake list         # canned data, no account needed
```

`connect` accepts a device name or id. It opens the tunnel, waits until Talk2M reports the user
tunnel online, connects the device, and routes the Ewon's LAN subnet via the device's VPN IP. If that
subnet overlaps a network the host is already on (typical laptop LAN, `192.168.1.0/24` and friends),
it falls back to host routes for the Ewon plus its known LAN devices instead, the same fallback
eCatcher uses (see PROTOCOL.md §3 step 7) -- so `ip route` will show one `/32` per host rather than
the Ewon's subnet, depending on what network you're running from. On exit it removes the route, disconnects the device, closes the
user tunnel and ends the session. Once the tunnel is up, `connect` prints exactly one line to stdout,
flushed immediately, of the form `connected <device name> <gateway ip> <interface>` -- everything else
goes to stderr, so a script can block on that line to know when the tunnel is ready without scraping
narration.

Two-factor accounts: `--send-sms` requests a code, then pass it with `--sms-code`. Unattended use
needs a user without 2FA.

`python3 -m talk2m <command>` and `./talk2m_connect.py <command>` are the same program.
Set `TALK2M_BACKEND=fake` (or pass `--backend fake`) to run against canned data — useful for trying
the commands out without an account.

## How it works

```
talk2m/  (talk2m_connect.py is a thin shim over this)
  |  XML-RPC/HTTPS -> https://client.api.talk2m.com/clientServices/<Module>/index.php
  |     login returns the session token AND the OpenVPN client certificate
  |     getVpnServerEndPointInfo(deviceId) -> which client.vpnNN.talk2m.com to dial
  |     connectDevice(deviceId)            -> the Ewon's VPN IP
  |
  +-> openvpn (dev tap, AES-256-GCM) to the Talk2M VPN server
  +-> ip route add <ewon lan>/<mask> via <ewon vpn ip>
```

Everything about the protocol — call sequence, types, fault codes, and the traps that cost hours —
is in **[PROTOCOL.md](PROTOCOL.md)**. Read it before changing the client.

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
- **Never commit credentials.** `~/.talk2m.json` lives outside the repo; `.gitignore` also covers a
  local `.talk2m.json`. `dump` redacts `userCertificate` because it contains the VPN private key.
- **Do not redistribute `src/`.** It is decompiled HMS code, kept locally as the reference for
  interoperability work. It is gitignored deliberately; keep it that way.

## Not built yet

- **NAP/stunnel (443) fallback** for sites where both UDP 1194 and TCP are blocked. eCatcher wraps
  OpenVPN in stunnel there; see `Talk2MClientStunnel.ovpn` and `stunnel.conf` in the eCatcher install.
- **systemd unit** for always-on tunnels (restart on failure, clean teardown on stop).
- **Multi-device access** in one process (needs one Talk2M user per concurrent device).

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

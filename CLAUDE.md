# CLAUDE.md

Working notes for Claude Code in this repo. Read `PROTOCOL.md` before touching the protocol layer —
it is the reverse-engineering record and it is accurate; prefer it over inference.

## What this is

A single-file Python client (`talk2m_connect.py`, stdlib only) that reimplements HMS eCatcher's
Talk2M protocol so Ewon VPN tunnels can be opened from Linux and from scripts. Reverse-engineered
from eCatcher 7.0.3 for interoperability with the user's own Talk2M Pro account. Working end to end.

## Ground rules

- **Never put credentials in the transcript.** Not in commands, not in test scripts, not echoed from
  a file. They belong in `~/.talk2m.json` (chmod 600) or `TALK2M_*` env vars. Never run the XML-RPC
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

## Layout

| path | what |
|---|---|
| `talk2m_connect.py` | the client: `list`, `dump`, `connect` |
| `PROTOCOL.md` | protocol map, call sequence, fault codes, verification status |
| `README.md` | user-facing docs |
| `src/xmlrpc-client/` | decompiled Talk2M SDK — the interfaces under `xmlrpc/*/` *are* the API docs |
| `src/ecatcher/` | decompiled eCatcher app; `Model.login`, `ConnectionController`, `OpenVpnManager`, `gui/workers/StartConnectionWorker` hold the real flow |

`src/` is gitignored and may be absent on a fresh clone; see README for how to regenerate it with CFR
from a Windows eCatcher install.

## Conventions

- Python 3.9+, **standard library only**. No dependencies — the point is to drop one file on a box.
- Keep it one file. It is a tool, not a package.
- `%`-formatting and plain `subprocess`, matching what is there.
- Platform-dependent behaviour goes behind `IS_WINDOWS` (`is_admin`, `find_openvpn`, `route`,
  the openvpn log regexes). Linux is the target; Windows support exists for testing next to eCatcher.
- Every API call in `dump` goes through `_collect`, which records a fault per key instead of aborting
  — many calls are role-gated and fail for non-admin users.

## Checks

```bash
python3 -m py_compile talk2m_connect.py
./talk2m_connect.py list        # cheapest live end-to-end check; also the canary after HMS updates
```

There is no test suite. Live calls are the only real verification, so keep changes small and check
`list` still works after touching the transport or login.

## Open work

See "Not built yet" in README: stunnel/443 fallback, systemd unit, multi-device sessions. Also
outstanding and non-technical: getting HMS's written OK for third-party client use.

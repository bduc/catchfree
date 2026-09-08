# Talk2M / eCatcher protocol notes

Reverse-engineered from the local install of **eCatcher 7.0.3** (`C:\Program Files (x86)\eCatcher-Talk2M`),
by decompiling `eCatcher-7.0.3.jar` and `xmlrpc-client-7.0.3.jar` with CFR (see `src/`), cross-checked
against `Talk2mVpnService\logs\talk2mVpnService.log` and `%APPDATA%\.talk2M\ecatcherError.log`.

Purpose: interoperability — driving our own Talk2M Pro account from Linux / unattended.
Not a documented or supported API. It can change without notice on any eCatcher or Talk2M release.

---

## 1. Architecture

```
eCatcher.exe (Java Swing GUI)
   |  (1) XML-RPC over HTTPS  ->  https://client.api.talk2m.com/clientServices/<Module>/index.php
   |         login, fleet list, certificates, connect/disconnect device
   |
   |  (2) local TCP control socket -> Talk2mVpnService  (127.x.x.x:port from conf\portused.txt)
   |         "start <host> <port> <certdir-prefix> tap <UDP|TCP> netsh"
   |         "route add <net> <mask> <gw> <metric>" / "route del" / "shutdown"
   |
   +-> Talk2mVpnService (C++ Windows service, SYSTEM)
          spawns bin\openvpn.exe --config <certdir-prefix>talk2mclient.ovpn
          drives it through the OpenVPN management interface (127.x.x.x:3000-3999)
          TAP-Windows 9.21 adapter named "Talk2m-eCatcher"; stunnel for the 443/NAP fallback
```

**The tunnel itself is stock OpenVPN.** Nothing proprietary happens at the VPN layer — the Windows
service exists only to hold the TAP driver, routes and elevation. On Linux, `openvpn` replaces the
whole right-hand side; only leg (1) has to be reimplemented.

Everything is layer 2: `device = "tap"` is hardcoded (`OpenVpnManager.java:82`). Server pushes
`topology subnet`, `ifconfig 10.x.y.z 255.255.0.0`, `comp-lzo no`, `ping 10 / ping-exit 300`,
`cipher AES-256-GCM`. The client and every Ewon you connect to sit in the same /16 on the VPN server.

## 2. XML-RPC API

Base URL (from `RpcFactories.getXmlRpcFactories`):

```
https://client.api.talk2m.com/clientServices/<Module>/index.php
```

**The host is hardcoded in the client** — `Model.getServerName()` returns `client.api.talk2m.com`,
matching `Defaults.AS_HOSTNAME`. Getting this wrong costs hours, so: the `<connection><server_name>`
value `as.pro.talk2m.com` in `%APPDATA%\.talk2M\ecatcherConfig.xml` is a **legacy settings default**
(`SettingsManager.java:147`) and is *not* the API host. That old host is now a decommissioned stub:
Apache serves a static 474-byte file there (it comes back with `etag`/`last-modified`/`accept-ranges`,
i.e. no PHP is executing) that faults `1100 This version of eCatcher is no longer supported` for every
request, whatever method, version header or credentials you send. The SDK sample in `Example.java` is
equally stale — it points at `as.pro.talk2m.com/services/`, a path that no longer exists either.

Modules: `Session`, `Connections`, `Devices`, `Users`, `Accounts`, `DeviceManagement`. Method names are
`<RemoteClass>.<method>` and the remote class is **not** the URL segment: `Connections/index.php` serves
`Connection.connectDevice`.

Transport (`XmlRpcClient.java`): plain Apache XML-RPC over HTTPS, standard trust store,
`BROWSER_COMPATIBLE_HOSTNAME_VERIFIER` — **no certificate pinning**, so a MITM proxy can capture
traffic. `client.api.talk2m.com` presents an ordinary public certificate (DigiCert Global G2, TLS 1.3),
so the system trust store just works.

Request headers: `eCatcher: <revision>` (`Version.getApplicationVersion().toString()`, from the jar
manifest's `Implementation-Version`, so `7.0.3`; `"DEV"` when unset), `Accept-Language`,
`Format-Language`, `Accept-Encoding: gzip`, and `User-Agent: Apache XML RPC 5.0.0 (Commons
httpComponents httpclient Transport)` (`user.agent` in `XmlRpcClient.properties` inside
`xmlrpc-client-5.0.0.jar`). An `InvalidClientInterfaceVersion` fault exists, so the revision header is
worth sending accurately — though on the live host neither it nor the User-Agent gates access today.

Fault codes (mapped in `T2MExceptionFactory`), observed live:

| code | meaning |
|---|---|
| `1001` | `InvalidClient` — "Client not found". In practice: you called the legacy `startAndGetInfo` |
| `1004` | `InvalidClientInterfaceVersion` |
| `1050` | `InvalidCredentials` — "Incorrect Login" |
| `1051` | `InvalidToken` — "Your session has expired" |
| `1100` | `InternalError` — also what the decommissioned `as.pro` stub returns |

### Login

**Use the two-step call, always — 2FA or not.** eCatcher 7 never calls `Session.startAndGetInfo`
(`Model.login()`, `Model.java:196`); that legacy entry point answers fault `1001 InvalidClient`
("Client not found") on the live server no matter what you pass it. The real call is:

```
Session.startAndGetInfoWithSecondStep(
    {username, password, accountName, smsCode},        # UserCredentials, password in clear (TLS only)
    {uniqueID: "4A356906-CE21-11DE-9CEA-618356D89593"}, # ClientInfo -- see below
    {sendSmsToPrimaryPhone, rememberThisComputer, isTwoStepAutorized, clientIdentification}
) -> StartupInfo
```

`ClientInfo.uniqueID` identifies the eCatcher **application**, hardcoded in `Model.login()` — it is
*not* per-installation. (Observed: once the right method is used, the server accepts other UUIDs too,
but send eCatcher's.) The `<ClientUniqueId>` in `ecatcherConfig.xml` is unrelated to it: that feeds
`clientIdentification`, the remember-this-computer fingerprint built by
`Model.computeClientIdentification` as `V1//savedClientId//MAC//user.name//volumeId//`.

If the response carries a non-null `twoStepAuthenticationInfo`, 2FA is required: the login did not
complete, and you must repeat the call with `smsCode` set (`sendSmsToPrimaryPhone: true` triggers the
text). Otherwise `StartupInfo` is fully populated:

| field | meaning |
|---|---|
| `token` | session token, first argument of every other call |
| `userCertificate` | `{ca, cert, pvk}` — **the OpenVPN client credentials, PEM strings** |
| `deviceInfos` | full fleet: `id`, `name`, `sn`, `lanIp`, `subnetMask`, `description`, `poolIds`, … |
| `DeviceConnectionInfos` | per device: `deviceId`, `vpnIp`, `connectionStatus`, `connectedUserIds` |
| `loggedUserInfo` | `id` = our user id, needed for `getUserConnectionInfo` |
| `poolInfos`, `roleList`, `accountPublicInfo`, `credit`, `featureSwitches`, `consumptionInfo` | account context |

**The VPN certificate arrives with the login response** (`Model.java:327`). `Connection.getCertificate(token)`
returns the same `{ca, cert, pvk}` on demand. This is why `%APPDATA%\.talk2M\temp\<guid>\` only exists
while connected — the certs are session material, not a static bundle.

Two-factor: login raises `TwoFactorAuthenticationCodeRequired`, then

```
Session.startAndGetInfoWithSecondStep(
    {username, password, accountName, smsCode},
    {uniqueID},
    {sendSmsToPrimaryPhone, rememberThisComputer, clientIdentification, ...}) -> StartupInfo
```

`rememberThisComputer` + `clientIdentification` is how eCatcher avoids re-prompting; the response's
`twoStepAuthenticationInfo` carries `remainingAttemptCount`, phone-number tails, wrong-code flags.
**If 2FA is enforced on the account, unattended login needs a dedicated user without it.**

### Connection module (remote class `Connection`)

```
getVpnServerEndPointInfo(token, deviceId) -> {id, name, friendlyName, EndPoints:[{hostname, ip, protocol, port}]}
getCertificate(token)                     -> {ca, cert, pvk}
getUserConnectionInfo(token, userId)      -> {id, vpnIp, connectionStatus, connectedDeviceIds, ...}
getDeviceConnectionInfo(token, deviceId)  -> {deviceId, vpnIp, connectionStatus, connectedUserIds, ...}
getDeviceConnectionInfos(token, [ids])    -> list of the above
connectDevice(token, deviceId)            -> DeviceConnectionInfo
disconnectDevice(token, deviceId)
disconnectUser(token, userId)
closeUserTunnel(token)
wakeup(token, deviceId) / offline(token, deviceId)
getCurrentConnectionUsage(token) / getRemainingCurrentConnection(token)
getVpnServer / getVpnServerInfo           (deprecated)
```

`protocol`: **0 = UDP, 1 = TCP, 2 = NAP** (NAP = the stunnel-wrapped 443 fallback).
`connectionStatus` (`ConnectionStatusEnum`): 1 Disabled, 2 Offline, **3 Online**, 4 WakingUp, 5 WaitingApproval.

Useful faults: `ClientNotConnectedToVPN`, `DeviceNotOnline`, `EwonOffline`, `SessionExpired`,
`MaximumNumberOfConnectedUserReached`, `MaximumNumberOfConnectedDeviceReached`, `MaxTraficReached`,
`OutOfCredit`, `InvalidCredentials`, `PasswordExpired`.

### The rest of the API surface

The decompiled interfaces in `src/xmlrpc-client/.../xmlrpc/*/` are the authoritative method list —
each is a plain Java interface, so it reads as documentation. URL module → remote classes it serves:

| URL module | remote classes |
|---|---|
| `Session` | `Session`, `Servers`, `Informations` |
| `Accounts` | `Account`, `Contract`, `FinancialTransaction`, `Contact`, `Security`, `M2U`, `ApplicationTokenService` |
| `Users` | `User`, `UserGroup`, `Role` |
| `Devices` | `Device`, `DevicePool` |
| `Connections` | `Connection` |
| `DeviceManagement` | `Firmwares` |

Read-only calls worth knowing, beyond what login already returns — these are what the eCatcher UI
shows on its Fleet/Users/Pools/Account pages, and what `catchfree.py dump` collects:

- `Device.getServiceInfos` / `getLanDeviceInfos` / `getInventoryInfos` (batch, take a device-id list)
- `Device.getApplicationSupportedByTunnel` / `getTunnelMesureResult` / `retrieveEwonConfiguration` (per device)
- `Firmwares.getDevicesFirmwareInformationAndFleetDescription(token, ids, lang)` — the firmware
  status columns; `getDevicesFirmwareUpgradeInformation` for what an upgrade would do
- `DevicePool.getList` / `getInfos` (pool → `deviceList`), `UserGroup.getList` / `getInfos`
  (group → `userList`, the only route to user ids: there is no `User.getList`), `Role.getList` / `getInfos`
- `Account.getInfo` / `getPublicInfo` / `getCurrentConsumption`, `Contract.getCurrentInfo`,
  `FinancialTransaction.getRemainingCredit` / `getCurrency` / `getCurrentMonthConsumption`
- `Servers.getVpnServerListInAccount` / `getVpnServerList` / `getMyLocation` / `getLocations`
  (the last three take no token), `Connection.getCurrentConnectionUsage` / `getRemainingCurrentConnection`
- `ApplicationTokenService.getApplicationTokens` — metadata only (`prefix`, not the secret)

Many are role-gated: an account admin sees all of it, a plain user gets faults on the account-level
ones. `dump` records the fault per key rather than aborting.

### The per-device logbook

Talk2M keeps a log per device. Three calls, and one of them is the only write catchfree makes.

```
Device.getLogLines(token, deviceList, categoryList, fromIndex, count) -> LogLinesBlock
Informations.getLogCategoryList()                                     -> StringList
Device.addLogLine(token, deviceId, categoryList, message)             -> void   [WRITE]
```

`LogLinesBlock` = `{startIndex, endIndex, lines, moreData, message, code}`. `lines` is a plain
string list; eCatcher only trusts it when `code == 0`.

**`count` is negative for "the most recent N".** `getLogLines(token, [id], [], "", -50)` is eCatcher's
own call for a device's recent history (`Ewon.getEwonLog`): an empty `fromIndex`, and a negative
count meaning "walk backwards from the end". A positive count with the previous block's `endIndex`
is how it pages forwards. An empty `categoryList` means no filter.

A line's own format, per eCatcher's parser (`gui/pages/common/LogToEntries.convertLine`):

```
<yyyy-MM-ddTHH:mm:ss, UTC> <CATEGORY>:<ENTITY>:<ENTITY>:…:<message>
```

Entities are `DEV<id>`, `USR<id>`, `ACC<id>`, `POO<id>`, `GRP<id>`, resolved to names client-side.
A message left by a person starts `LOG>` (`LogEntry.isALogbookEntry`). Categories eCatcher itself
uses (`model/LogAccountCategoryEnum`): `USERLOG`, `OPERATORLOG`, `ADMINLOG` for messages people
leave, `USERSTATUS`, `EWONSTATUS`, `USER_EWON_CONNECTION`, `INFO`, `ERROR`, `DEBUG`, `SUPPORT`,
`NONE` for what Talk2M writes itself. Ask `getLogCategoryList` rather than assuming this list — it
is what the account defines. (`LogAccountCategoryEnum` marks the three `*LOG` categories
`isBase64Encoded`, but the decompiled constructor drops the flag and nothing in eCatcher decodes a
log line, which reads as "lines are plain text". That inference was wrong, and section 6 has what
the wire actually returned: it is the line written with **no** category that comes back base64.)

`addLogLine` writes one line, immediately and permanently: `Devices/Device.java` and
`Users/User.java` expose `getLog`, `getLogLines` and `addLogLine` and **nothing that deletes or
edits one**. eCatcher's own use is the disconnect prompt (`LeaveAMessageDialogLogout`), which sends
exactly one category — the "recipient" of the message — and the text as typed.

## 3. The connect sequence

From `StartConnectionWorker.tryIt()` + `ConnectionController`:

1. `Session.startAndGetInfo(...)` → `token`, `userCertificate`, `deviceInfos`, `loggedUserInfo.id`.
2. `Connection.getVpnServerEndPointInfo(token, deviceId)` → candidate endpoints for the VPN server
   **that this device is homed on** (`client.vpnNN.talk2m.com`). Device-dependent — do not cache it
   across devices.
3. Pick an endpoint: eCatcher probes UDP/TCP/NAP reachability first (`Talk2mConnection` jar,
   `ConnectionChecker`) and takes the first supported one, preferring UDP 1194.
   Failed endpoints are remembered and skipped on retry.
4. If a tunnel to a *different* VPN server is up, tear it down (`closeVPN`), then bring OpenVPN up
   with the certs from step 1.
5. Poll `Connection.getUserConnectionInfo(token, userId)` every 250 ms until `connectionStatus == 3`
   (timeout 240 iterations). This is how the client learns Talk2M has seen the tunnel.
6. `Connection.connectDevice(token, deviceId)` → `DeviceConnectionInfo.vpnIp` — the Ewon's address
   on the VPN. Talk2M brings the device side up. Only one device at a time per user session:
   the previous one is `disconnectDevice`d first.
7. Route the machine LAN behind it: `route add <lanIp>/<subnetMask> via <device vpnIp>`, taking
   `lanIp`/`subnetMask` from `DeviceInfo`. If that subnet overlaps something local, eCatcher falls
   back to host routes for the Ewon plus each known LAN device.
   Observed: `route add 192.168.77.0 255.255.255.0 10.219.12.30 30`.
8. Teardown: `disconnectDevice` → `closeUserTunnel` → stop openvpn → `Session.stop(token)`.

Also seen at step 5/6 on Windows: the service opens a UDP socket and sends one packet to the TAP
broadcast address (`10.x.255.255:1234`, "tunnelBroadcaster"). Purpose unconfirmed — likely the
layer-2 presence announcement. Cheap to replicate if step 5 never reaches status 3.

## 4. OpenVPN configuration

Template: `Talk2mVpnService\conf\Talk2MClient.ovpn` (stunnel variant: `Talk2MClientStunnel.ovpn`).
Linux equivalent, with the Windows-only directives dropped (`--dev-node`, `ip-win32 netsh`,
`service Talk2MOpenVpnExitEvent`, `management-hold`):

```
client
dev tap
proto udp
float
remote <endpoint.hostname> <endpoint.port>
ca   ca.crt
cert client.crt
key  client.key
tls-version-min 1.2
data-ciphers AES-256-GCM:AES-128-GCM
resolv-retry infinite
nobind
comp-lzo            # server pushes "comp-lzo no"; on OpenVPN >= 2.6 add "allow-compression yes" or drop both
persist-key
persist-tun
verb 3
mute 20
remote-cert-tls server
tls-exit
```

Server identity: CA `CN=Talk2M Certification Authority, O=eWON sa`, leaf
`CN=client.vpnNN.talk2m.com, O=HMS Industrial Networks SA` with TLS Web Server Authentication EKU —
`remote-cert-tls server` is enough.

For the NAP/443 case, stunnel wraps it: see `conf\stunnel.conf` + `Talk2MClientStunnel.ovpn`
(openvpn talks TCP to a local stunnel listener, stunnel does TLS to the Talk2M endpoint).

## 5. Practical notes and risks

- **Terms of use.** HMS does not sanction third-party clients. Worth asking HMS/your distributor for
  written OK, or for whatever OEM arrangement exists, before this becomes production.
- **Account slots.** Logging in as an existing human user will fight over the session and the
  concurrent-connection quota. Create a dedicated Talk2M user for automation, without 2FA, with
  access limited to the pools it needs.
- **One device per session.** `connectDevice` implicitly disconnects the previous device. Parallel
  access to several Ewons needs several Talk2M users.
- **Fragility.** No pinning and a versioned client header — HMS can tighten either at any time.
  Pin our client to a known-good `eCatcher:` revision and expect to re-check after HMS releases.
- **Verification path.** No cert pinning means eCatcher's own traffic can be captured through a MITM
  proxy (it even has a proxy setting in the GUI) to confirm anything ambiguous here. The faster check
  is simply running the prototype against the real server.

## 6. Verification status

| leg | status |
|---|---|
| TLS to `client.api.talk2m.com` | **live-verified** — public DigiCert cert, system trust store, no pinning |
| XML-RPC framing, headers, `<RemoteClass>.<method>` naming | **live-verified** (faults 1050/1051 returned correctly) |
| `startAndGetInfoWithSecondStep` login, token, `userCertificate`, `deviceInfos` | **live-verified** with real credentials (`list`, on Windows, 2026-09-04) |
| `getVpnServerEndPointInfo`, `connectDevice`, routing | **live-verified** (2026-09-04) |
| OpenVPN tunnel on Linux | **live-verified** — tunnel up, device connected, LAN routed (2026-09-04) |
| `getLogLines` / `getLogCategoryList` / `addLogLine` | **live-verified** (2026-09-07) — role 197443 permits all three. A note typed in the GUI arrived, and eCatcher's own lines from the same day read back correctly. See below: the wire format is not what section 4 inferred |
| The desktop front end, end to end | **live-verified** (2026-09-08) — tunnel opened from `catchfree gui` and used for real work |

The full chain of section 3 has been executed end to end against production Talk2M, from a Linux
host with no eCatcher and no Windows involved. Not yet exercised: the NAP/stunnel (443) fallback,
and parallel access to several Ewons (needs one Talk2M user per concurrent device).

**A line written with no category comes back base64-encoded**, which section 4 inferred otherwise
from eCatcher's parser. Posting `Test` with an empty category list filed it as `INFO` and returned
`USR197443:DEV2453227:VGVzdA==`. eCatcher's own lines from the same day do carry a category and read
back as typed, so naming one (`USERLOG`) is the fix — though a post-fix write of ours has not itself
been read back yet. Undocumented anywhere in the SDK; observed on the account.

Both halves live in `backend.py`: `default_log_category()` never writes category-less, and
`decode_log_line()` recovers the older lines that already are. That decode is deliberately
conservative, because an ordinary short word can be base64-alphabet-shaped — it demands structure, a
clean `validate=True` round trip, and a plausible result before rewriting anything a person wrote.

## 7. Running the prototype

```
set CATCHFREE_ACCOUNT / CATCHFREE_USER / CATCHFREE_PASSWORD
python catchfree.py list                 # API only, no tunnel, any OS, no privileges
sudo -E ./catchfree.py connect <name>    # Linux: needs root
```

`list` exercises the entire API leg (login, token, certificate, fleet) without touching the network
stack — the cheapest way to confirm the protocol still matches.

`connect` runs on Linux and Windows, but **Linux is the intended target**. On Windows it borrows
eCatcher's own `Talk2m-eCatcher` TAP adapter (and its bundled `openvpn.exe` if OpenVPN isn't
installed), which only one process can hold: eCatcher must be disconnected first, and it needs an
elevated shell. Linux has no such contention — openvpn creates its own tap device.

## 8. Files

- `src/xmlrpc-client/` — decompiled Talk2M API client (the SDK, incl. `client/Example.java`)
- `src/ecatcher/` — decompiled eCatcher application (`business/`, `gui/workers/StartConnectionWorker.java`)
- `catchfree.py` — Linux prototype implementing section 3
- `tools/cfr.jar` — decompiler used

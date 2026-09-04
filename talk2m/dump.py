"""Everything the API will tell us, collected into one JSON-able dict.

Many of these calls are role-gated -- an account admin sees all of it, a plain
user faults on the account-level ones -- so each is recorded independently and
a fault becomes an _error entry rather than the end of the dump.
"""

import copy
import datetime


def json_default(obj):
    if isinstance(obj, datetime.datetime):
        return obj.isoformat()
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", "replace")
    return str(obj)


def _collect(target, key, call, fn, *args):
    """Run one API call into target[key]; record the fault instead of aborting."""
    try:
        target[key] = call(fn, *args)
    except Exception as exc:
        target[key] = {"_error": str(exc)}


def collect(api, account, user, full=False, include_config=False, language="en"):
    token, call = api.token, api._call

    startup = copy.deepcopy(api.startup)
    # StartupInfo carries the OpenVPN client identity, private key included.
    if startup.get("userCertificate"):
        startup["userCertificate"] = {"_redacted": "contains the VPN private key (pvk)"}
    # ...and the live session token, a different secret: it authorises
    # connectDevice on the account until it expires, and a dump is the kind of
    # artefact people paste into tickets and issue trackers.
    if startup.get("token"):
        startup["token"] = {"_redacted": "the live Talk2M session token"}

    devices = startup.get("deviceInfos") or []
    device_ids = [d["id"] for d in devices]
    connections = {c["deviceId"]: c for c in (startup.get("DeviceConnectionInfos") or [])}
    for device in devices:
        device["connection"] = connections.get(device["id"])

    out = {
        "meta": {
            "generated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "server": api.server,
            "account": account,
            "user": user,
            "userId": api.user_id,
            "deviceCount": len(devices),
            "source": "eCatcher clientServices XML-RPC (reverse-engineered, see PROTOCOL.md)",
        },
        "session": startup,
        "devices": devices,
    }

    acct = out["accountDetail"] = {}
    _collect(acct, "info", call, api.api("Account").getInfo, token)
    _collect(acct, "publicInfo", call, api.api("Account").getPublicInfo, token)
    _collect(acct, "consumption", call, api.api("Account").getCurrentConsumption, token)
    _collect(acct, "contract", call, api.api("Contract").getCurrentInfo, token)
    _collect(acct, "contractDescription", call, api.api("Contract").getCurrentContractDescription, token)
    _collect(acct, "remainingCredit", call, api.api("FinancialTransaction").getRemainingCredit, token)
    _collect(acct, "currency", call, api.api("FinancialTransaction").getCurrency, token)
    _collect(acct, "currentMonthConsumption", call, api.api("FinancialTransaction").getCurrentMonthConsumption, token)
    _collect(acct, "passwordPolicy", call, api.api("Security").getPasswordPolicy, token)
    _collect(acct, "m2webHosts", call, api.api("M2U").getHostList, token)
    _collect(acct, "apiTokens", call, api.api("ApplicationTokenService").getApplicationTokens, token)
    _collect(acct, "contacts", call, api.api("Contact").getList, token)

    org = out["organisation"] = {}
    _collect(org, "groupIds", call, api.api("UserGroup").getList, token)
    if isinstance(org["groupIds"], list):
        _collect(org, "groups", call, api.api("UserGroup").getInfos, token, org["groupIds"])
        user_ids = sorted({uid for g in (org["groups"] if isinstance(org["groups"], list) else [])
                           for uid in (g.get("userList") or [])})
        org["userIds"] = user_ids
        if user_ids:
            _collect(org, "users", call, api.api("User").getInfos, token, user_ids)
    _collect(org, "roleIds", call, api.api("Role").getList, token)
    if isinstance(org["roleIds"], list):
        _collect(org, "roles", call, api.api("Role").getInfos, token, org["roleIds"])
    _collect(org, "poolIds", call, api.api("DevicePool").getList, token)
    if isinstance(org["poolIds"], list):
        _collect(org, "pools", call, api.api("DevicePool").getInfos, token, org["poolIds"])
    _collect(org, "editablePoolIds", call, api.api("DevicePool").getEditableList, token)
    _collect(org, "authorizedClients", call, api.api("User").getAuthorizedClients, token, api.user_id)

    fleet = out["fleet"] = {}
    if device_ids:
        _collect(fleet, "services", call, api.api("Device").getServiceInfos, token, device_ids)
        _collect(fleet, "lanDevices", call, api.api("Device").getLanDeviceInfos, token, device_ids)
        _collect(fleet, "inventory", call, api.api("Device").getInventoryInfos, token, device_ids)
        _collect(fleet, "firmware", call,
                 api.api("Firmwares").getDevicesFirmwareInformationAndFleetDescription, token, device_ids, language)
        _collect(fleet, "firmwareUpgradeInfo", call,
                 api.api("Firmwares").getDevicesFirmwareUpgradeInformation, token, device_ids, language)

    net = out["network"] = {}
    _collect(net, "vpnServersInAccount", call, api.api("Servers").getVpnServerListInAccount, token)
    _collect(net, "defaultVpnServer", call, api.api("Servers").getDefaultVpnServer, token)
    _collect(net, "vpnServerLocation", call, api.api("Servers").getVpnServerLocation, token)
    _collect(net, "vpnServerList", call, api.api("Servers").getVpnServerList)
    _collect(net, "myLocation", call, api.api("Servers").getMyLocation)
    _collect(net, "locations", call, api.api("Servers").getLocations, True)
    _collect(net, "connectionCheckerVersion", call, api.api("Servers").getConnectionCheckerVersion)
    _collect(net, "currentConnectionUsage", call, api.api("Connection").getCurrentConnectionUsage, token)
    _collect(net, "remainingConnections", call, api.api("Connection").getRemainingCurrentConnection, token)

    if full:
        # Per-device calls: one round trip each, so opt-in.
        for device in devices:
            extra = device["detail"] = {}
            _collect(extra, "vpnEndpoints", call, api.api("Connection").getVpnServerEndPointInfo, token, device["id"])
            _collect(extra, "applications", call, api.api("Device").getApplicationSupportedByTunnel, token, device["id"])
            _collect(extra, "tunnelMeasure", call, api.api("Device").getTunnelMesureResult, token, device["id"])
            if include_config:
                _collect(extra, "ewonConfiguration", call,
                         api.api("Device").retrieveEwonConfiguration, token, device["id"])

    return out

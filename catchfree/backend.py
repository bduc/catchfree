"""The seam every front-end programs against.

Three implementations: DirectBackend does the work in this process (and needs
root to connect), ServiceBackend will talk to the daemon over a socket in
phase 2, FakeBackend answers from canned data so the GUI can be built without
touching production Talk2M.
"""

import abc
import base64
import binascii
import collections
import datetime
import threading
import time
from typing import List, NamedTuple, Optional

from . import dump as dump_module
from . import stats as stats_module
from .errors import Fault, Talk2MError, describe_fault, not_logged_in
from .protocol import Talk2M
from .session import ConnectSession, Event, State, STEPS

STATUS_NAMES = {1: "disabled", 2: "offline", 3: "online", 4: "waking", 5: "approval"}
LOG_LIMIT = 500

# How many of a device's most recent logbook lines device_log() asks for when
# nobody says otherwise. eCatcher's own logbook panel reads 10 and its activity
# page reads 1000 (src/ecatcher LogbookReadMessagesWorker, Ewon.getNormalEwonLogs);
# 50 sits between them -- enough history to answer "what happened at this site
# lately" in one screen without pulling a year of status noise across the socket.
DEVICE_LOG_LINES = 50

# How long DirectBackend.fleet() may reuse the last Connection.getDeviceConnectionInfos
# answer before asking Talk2M again. This is the live half of a fleet row --
# status/vpnIp/connectedUsers/lastSeen -- and it is exactly what used to go stale
# forever at login (see this task: `startup["DeviceConnectionInfos"]` was set once,
# during login, and fleet() just kept reading that same snapshot). Short enough that
# a GUI window left open stops lying about who is connected within a handful of
# seconds rather than however long the process lives; long enough that one render's
# worth of fleet() calls (or one poll tick) costs at most one round trip, not one per
# call. Deliberately NOT the session-long cache _ensure_firmware/_ensure_users use --
# see their own docstrings for why those are cached for the whole session: firmware
# and holder *names* barely change. Connection *state* is the opposite of that; it is
# expected to change the moment anyone on the account opens or closes a tunnel, which
# is the entire bug this cache exists to bound rather than to hide.
CONNECTION_INFO_TTL = 5.0


class LoginResult(NamedTuple):
    status: str                    # "ok" or "two_step_required"
    fleet: List[dict]
    two_step: Optional[dict] = None
    user_id: Optional[int] = None


def _last_seen(value):
    """DeviceConnectionInfo.lastStatusDate -> an ISO-8601 string, or None.

    protocol.py's ServerProxy is built with use_builtin_types=True, so a
    dateTime.iso8601 on the wire arrives here as a real datetime.datetime --
    and that must not escape a fleet row: rows cross a socket and an HTTP
    boundary and get JSON-encoded on the way, where a naive datetime is a
    serialisation failure (or, worse, a silent inconsistency between
    DirectBackend and ServiceBackend) waiting to happen. A string (already
    ISO, e.g. one that has already round-tripped through the daemon once)
    passes through unchanged. Anything else -- absent, or a shape Talk2M has
    never actually been observed to send, since this has not yet been
    checked against a live account -- becomes None rather than raising: an
    upstream surprise here must degrade to "unknown", not take the whole
    fleet listing down with it.
    """
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return None


def _display_name(entry):
    """One User.getInfos entry (or None/malformed) -> the name to show for it,
    or None when there isn't a usable one.

    Prefers `fullName` ("Jan Peeters") over `userName` (a login handle, e.g.
    "jpeeters") -- the human name is what actually answers "who has this
    open". Falls back to userName when fullName is blank, and to None -- the
    same "we do not know" convention `lastSeen`/`firmware` already use -- when
    neither is usable, or when there was no entry to look at at all: a
    role-gated User.getInfos (see _fetch_users), an id Talk2M's own answer
    never mentioned, or a session that has not resolved anything yet. Never
    invents a name and never falls back to the id here -- that is a rendering
    decision for whichever front-end shows the row (see cli.py's
    format_holders), not this function's to make.
    """
    if not isinstance(entry, dict):
        return None
    full = entry.get("fullName")
    if isinstance(full, str) and full.strip():
        return full
    user_name = entry.get("userName")
    if isinstance(user_name, str) and user_name.strip():
        return user_name
    return None


def _holder(user_id, my_id, user_map):
    """One connectedUserIds entry -> the shape every front end renders directly.

    Always exactly {"id", "name", "isMe"}, in every state -- the holder shape
    this task asks for. `name` is None when this id could not be resolved to a
    person: no user_map fetched yet (my_id is also None before login), a
    role-gated User.getInfos (see _fetch_users), or an id Talk2M's own answer
    never mentioned. It stays None rather than a guess -- an unresolved holder
    keeps its id and says so, never a blank and never an invented name. `isMe`
    is decided purely by comparing `user_id` to `my_id` -- this session's own
    user id, straight off StartupInfo.loggedUserInfo.id (see Talk2M.user_id in
    protocol.py) -- never by comparing names, which is exactly the case an
    unresolved name would get wrong.
    """
    try:
        entry = (user_map or {}).get(user_id)
    except TypeError:
        # user_id itself is not hashable (e.g. a list) -- a shape Talk2M has
        # never been observed to send inside connectedUserIds, but the same
        # "degrade, do not raise" rule applies here as everywhere else in
        # this module.
        entry = None
    return {
        "id": user_id,
        "name": _display_name(entry),
        "isMe": my_id is not None and user_id == my_id,
    }


def _connected_users(info, my_id=None, user_map=None):
    """DeviceConnectionInfo.connectedUserIds -> a list of holder dicts, never None.

    Each element is `_holder()`'s shape. `my_id`/`user_map` default to None
    for any caller that has not resolved anything yet -- every id then reads
    as "not us, name unknown", the honest answer before a session exists at
    all (see service.py's _expected_fleet_keys, which calls fleet_rows() with
    neither). Anything that is not actually a list in connectedUserIds
    (absent, or a shape Talk2M has never been observed to send) becomes [],
    the same "no news" value as an empty list, rather than raising.
    """
    users = info.get("connectedUserIds")
    ids = list(users) if isinstance(users, (list, tuple)) else []
    return [_holder(user_id, my_id, user_map) for user_id in ids]


def _all_connected_user_ids(startup):
    """Every id that appears in connectedUserIds anywhere in this fleet, deduplicated.

    Not every user on the account -- User.getInfos is only ever asked about
    ids that actually show up holding a device: usually none, sometimes a
    handful, never the whole account's user list (see this task and
    _fetch_users below). Reads the same DeviceConnectionInfos fleet_rows()
    itself reads, so the set this returns is exactly the set fleet_rows()
    will need names for.
    """
    ids = set()
    for info in (startup.get("DeviceConnectionInfos") or []):
        if not isinstance(info, dict):
            continue
        users = info.get("connectedUserIds")
        if isinstance(users, (list, tuple)):
            ids.update(users)
    return ids


def _fetch_users(api, user_ids):
    """Best-effort UserInfo for exactly `user_ids`, keyed by id ->
    {"userName", "fullName"} -- the only two fields _display_name reads.

    Deliberately narrower than the UserInfo Talk2M actually returns: `email`
    and everything else on it never enters this map, let alone a fleet row
    that travels to a browser -- see this task's privacy note and
    DirectBackend._ensure_users' own docstring. Same contract as
    _fetch_firmware/_fetch_log_categories: role-gated like everything else
    this account may not be an admin for (whether THIS account can read user
    info at all is untested), one job, and no per-key fault slot to fall into
    -- so ANY failure (a fault, a shape Talk2M has never been observed to
    send) degrades to {}, never raises. An empty user_ids skips the call
    entirely, same as _fetch_firmware does for an empty device list.
    """
    if not user_ids:
        return {}
    try:
        infos = api._call(api.api("User").getInfos, api.token, list(user_ids))
        result = {}
        for entry in infos or []:
            if isinstance(entry, dict) and entry.get("id") is not None:
                result[entry["id"]] = {"userName": entry.get("userName"),
                                       "fullName": entry.get("fullName")}
        return result
    except Exception:
        return {}


def _unknown_firmware_status():
    """The `firmwareStatus` a row gets when nothing is known about it -- a
    device the firmware calls never mentioned, or a total fetch failure (see
    _fetch_firmware).

    None in every slot, deliberately: `securityUpgradeAvailable: False` here
    would read as "checked, and no, this device is fine", a claim this
    function is in no position to make. Only a real answer from Talk2M earns
    a `True` or a `False`; "we do not know" gets `None`, the same convention
    `lastSeen`/`_last_seen` already uses for "Talk2M did not say".
    """
    return {"status": None, "statusText": None, "securityUpgradeAvailable": None}


def _firmware_fields(firmware_map, device_id):
    """(firmware name, firmwareStatus) for one device out of a map _fetch_firmware built.

    `firmware_map` is None (no fetch attempted -- see DirectBackend._ensure_firmware,
    called lazily), or {} / missing this device (the fetch ran but failed, or Talk2M's
    answer simply never mentioned this id) -- all three collapse to the same "unknown"
    pair here, because a caller cannot tell them apart and should not need to.
    """
    entry = (firmware_map or {}).get(device_id)
    if not isinstance(entry, dict):
        return None, _unknown_firmware_status()
    status = entry.get("firmwareStatus")
    if not isinstance(status, dict):
        status = _unknown_firmware_status()
    return entry.get("firmware"), status


def _fetch_firmware(api, device_ids, language="en"):
    """Best-effort per-device firmware info, keyed by device id -> {"firmware", "firmwareStatus"}.

    Two Firmwares round trips, the same two calls eCatcher itself makes before it can
    show a firmware column (src/ecatcher's Ewon.getDeviceFirmwareInfo, then
    fetchFirmwaresInfos): getDevicesFirmwareInformationAndFleetDescription for the
    per-device status and current version id, then getFirmwaresInformation to resolve
    that version id to the human-readable name eCatcher's own fleet view shows.

    `currentFirwareVersionId` -- HMS's own typo, in DeviceFirmwareInfo.java -- is the
    key actually on the wire; the correctly-spelled version does not exist and reading
    it would just always return None.

    Both calls are role-gated like everything else this account might not be admin
    for (see dump.py's own `_collect`), and unlike dump.py there is no per-key fault
    slot to fall back into here: this function has exactly one job, handing
    fleet_rows() a firmware map, so on ANY failure of the first call -- a fault, a
    timeout, a shape Talk2M has never been observed to send -- the whole map degrades
    to {}. A failure of only the second call (the name lookup) is narrower and is
    handled on its own: every device still gets its real status/statusText/security
    flag from the first call, just `firmware: None` instead of a version string.
    Either way this never raises -- fleet_rows() renders an unknown device exactly as
    it would one this call never heard of, and a failure to read firmware must never
    stop someone opening a tunnel.

    Never calls Firmwares.upgradeFirmware, and nothing here should ever grow a call
    that does -- see CLAUDE.md and this project's read-only rule for every getter that
    is not one of the two named above.
    """
    if not device_ids:
        return {}
    try:
        info = api._call(api.api("Firmwares").getDevicesFirmwareInformationAndFleetDescription,
                         api.token, list(device_ids), language)
        entries = (info or {}).get("deviceFirmwareInfoList") or []
        by_device = {}
        version_ids = set()
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("deviceId") is None:
                continue
            by_device[entry["deviceId"]] = entry
            version_id = entry.get("currentFirwareVersionId")  # sic -- see docstring
            if version_id is not None:
                version_ids.add(version_id)
        names = {}
        if version_ids:
            try:
                firmwares = api._call(api.api("Firmwares").getFirmwaresInformation,
                                      api.token, list(version_ids), language)
            except Exception:
                # The name lookup is a nice-to-have on top of status/statusText, which
                # already came back fine above -- a device still gets a real status
                # and a real security flag, just no version string to show.
                firmwares = []
            for fw in firmwares or []:
                if isinstance(fw, dict) and fw.get("firmwareId") is not None:
                    names[fw["firmwareId"]] = fw.get("name")
        result = {}
        for device_id, entry in by_device.items():
            version_id = entry.get("currentFirwareVersionId")
            result[device_id] = {
                "firmware": names.get(version_id) if version_id is not None else None,
                "firmwareStatus": {
                    "status": entry.get("status"),
                    "statusText": entry.get("statusText"),
                    "securityUpgradeAvailable": bool(entry.get("securityUpgradeVersion")),
                },
            }
        return result
    except Exception:
        return {}


def fleet_rows(startup, firmware_map=None, my_id=None, user_map=None):
    """StartupInfo (+ optional firmware/holder info) -> the fleet as every
    front end wants to show it.

    `firmware_map` is an optional map from _fetch_firmware. `my_id`/`user_map`
    are this session's own user id and the id -> {"userName", "fullName"} map
    from _fetch_users (see DirectBackend._ensure_users); together they are
    what `_connected_users` needs to turn each row's raw connectedUserIds into
    holder dicts (id, name, isMe -- see `_holder`). All three default to None
    for any caller that has not fetched them at all -- every existing caller
    before firmware/holder resolution existed, and fleet_rows() itself when
    called with just one argument (service.py's _expected_fleet_keys, in
    particular, relies on this to still produce the full, current key set
    from a synthetic StartupInfo with nothing fetched behind it at all).
    """
    connections = {c["deviceId"]: c
                   for c in (startup.get("DeviceConnectionInfos") or [])}
    rows = []
    for device in startup.get("deviceInfos") or []:
        info = connections.get(device["id"], {})
        firmware, firmware_status = _firmware_fields(firmware_map, device["id"])
        rows.append({
            "id": device["id"],
            "name": device["name"],
            "sn": device.get("sn"),
            "description": device.get("description"),
            "lanIp": device.get("lanIp"),
            "subnetMask": device.get("subnetMask"),
            "vpnIp": info.get("vpnIp"),
            "status": STATUS_NAMES.get(info.get("connectionStatus"), "unknown"),
            "lastSeen": _last_seen(info.get("lastStatusDate")),
            "connectedUsers": _connected_users(info, my_id, user_map),
            "firmware": firmware,
            "firmwareStatus": firmware_status,
        })
    return sorted(rows, key=lambda row: row["name"].lower())


# -- the per-device logbook -------------------------------------------------
#
# Talk2M keeps a log per device, and eCatcher prompts for a note when a session
# ends (src/ecatcher's LeaveAMessageDialogLogout). Three calls are involved, and
# exactly one of them writes:
#
#   Device.getLogLines(token, deviceList, categoryList, fromIndex, count)
#       -> LogLinesBlock {startIndex, endIndex, lines, moreData, message, code}
#   Informations.getLogCategoryList()   -> the categories THIS account defines
#   Device.addLogLine(token, deviceId, categoryList, message)   -- the write
#
# addLogLine is the single documented exception to CLAUDE.md's "only ever call
# the getters" rule, at the user's explicit request. Everything below exists to
# keep that exception as narrow as it can be: nothing here writes unless a human
# typed text and a front end passed it in, an empty or non-text message never
# reaches Talk2M at all, and a refused write is never retried -- the SDK exposes
# no way to delete or edit a line once it is in (checked: Devices/Device.java
# and Users/User.java have getLog/getLogLines/addLogLine and nothing else), so
# every line written here is permanent and visible to the whole account.


def log_message(message):
    """The exact text a write would put in the log, or "" for anything that must not be.

    The one place "is this worth writing" is decided, so every backend and the
    daemon can agree without three copies of the rule. Two things are refused,
    both silently and both by returning "":

    - whitespace-only text, because "the user pressed OK on an empty box" is not
      a note, and
    - anything that is not a str at all. A message arrives as JSON from an
      unprivileged client, so it can be a number, a list, an object or a bool;
      none of those are a maintenance note, and str()-ing one into the account's
      permanent log would be inventing content nobody typed.
    """
    return message.strip() if isinstance(message, str) else ""


def log_categories_of(categories):
    """The category list a caller explicitly asked for: non-empty strings, stripped.

    Never invented -- an account's categories come from Informations.getLogCategoryList
    (see log_categories() below) -- and an empty list here means exactly one thing:
    nobody named a category. Non-strings are dropped rather than coerced, same
    reasoning as log_message: this is a value a crafted socket frame controls.

    This is deliberately NOT the last word on what addLogLine gets -- see
    default_log_category() below for what a caller who named nothing gets
    instead. An earlier version of this project called addLogLine with an
    empty category list whenever this came back empty, and that is the exact
    bug this task fixes: Talk2M answers a category-less write by filing the
    line as INFO and base64-encoding the message (observed on the account,
    not documented anywhere) -- see decode_log_line() below for the read-side
    half of the fix, and add_device_log() for the write-side half.
    """
    if not isinstance(categories, (list, tuple)):
        return []
    return [category.strip() for category in categories
            if isinstance(category, str) and category.strip()]


# The category a write gets when nobody named one. eCatcher's own "leave a
# message" dialog (LeaveAMessagePanel.menuElements, decompiled) always offers
# "to users" -- LogAccountCategoryEnum's USERLOG -- as the first and
# preselected recipient, before it even asks whether this user's role permits
# OPERATORLOG or ADMINLOG; there is no scenario in eCatcher's own UI where a
# human note goes out with no category at all. This project has no role
# information to gate the other two on, so it does not try to replicate that
# permission check -- it just prefers the same category eCatcher prefers.
DEFAULT_LOG_CATEGORY = "USERLOG"

# Preference order for default_log_category() below, matching MessageToEnum's
# own declaration order (TO_USERS, TO_OPERATORS, TO_ADMINISTRATORS) --
# eCatcher never offers a plain USERLOG/OPERATORLOG/ADMINLOG choice in any
# other order, so neither does this.
_HUMAN_LOG_CATEGORIES = (DEFAULT_LOG_CATEGORY, "OPERATORLOG", "ADMINLOG")


def default_log_category(available=None):
    """The one-element category list a write gets when the caller named none.

    `available` is this session's own Informations.getLogCategoryList answer,
    when the caller has one to offer (see DirectBackend._ensure_log_categories
    and FakeBackend.log_categories) -- used only to confirm the choice against
    what the account actually defines, never to block it: `getLogCategoryList`
    is role-gated like most of this API (see _fetch_log_categories) and a
    caller with no permission to read it, or one that has not asked, is not
    thereby forbidden to write. When `available` is empty or absent this
    always returns [DEFAULT_LOG_CATEGORY] -- eCatcher itself picks that
    category unconditionally, without ever consulting this list either (see
    DEFAULT_LOG_CATEGORY's own docstring), so a category list this project
    could not confirm is not a reason to guess something else. When
    `available` DOES name something, this prefers whichever of
    USERLOG/OPERATORLOG/ADMINLOG the account actually lists, in that order --
    still never refusing, just choosing the best-confirmed of the three
    eCatcher itself would offer, in case some account genuinely does not
    define USERLOG.

    Returns a list, not a bare string, because that is the shape addLogLine's
    categoryList parameter -- and this module's own log_categories_of() --
    already use everywhere else.
    """
    if available:
        for candidate in _HUMAN_LOG_CATEGORIES:
            if candidate in available:
                return [candidate]
    return [DEFAULT_LOG_CATEGORY]


def nothing_written():
    """The result of a write that deliberately did not happen.

    Same keys as a successful one, on purpose -- a front end reads `written`
    and never has to ask which shape it got.
    """
    return {"written": False, "deviceId": None, "message": "", "categories": []}


# -- decoding a base64-mangled log line back to what someone actually typed --
#
# Talk2M base64-encodes the message of a line written with no usable category
# (observed on the account this task fixes: `catchfree disconnect --note
# "Test"`, sent with an empty categoryList because of the bug log_categories_of()
# now documents, came back as "GMT INFO: USR197443:DEV2453227:VGVzdA=="). That
# write-side bug is fixed by default_log_category() above, but the lines it
# already wrote are permanent -- addLogLine has no delete or edit (see this
# module's own logbook note) -- so they read as base64 gibberish forever
# unless something decodes them back on the way out. This is that something.
#
# The decode is deliberately conservative: it must be UNAMBIGUOUS, or the line
# comes back exactly as it arrived. A plain-text note that happens to look
# base64-alphabet-shaped ("ABCD1234") must never be silently rewritten into
# something the person who typed it did not write.

_BASE64_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


def _split_log_payload(line):
    """A raw log line -> (prefix, payload), split on the LAST colon in it.

    `payload` is None when the line has no colon at all -- nothing to decode.
    Every line shape this project has seen carries its message as the final
    colon-delimited field: eCatcher's own colon-delimited grammar
    ("CATEGORY:DEV1:USR77:LOG>message", see log_block()'s own docstring) and
    the one raw encoded line observed on a real account
    ("...INFO: USR197443:DEV2453227:VGVzdA==", no LOG> marker, USR before
    DEV -- see this task) both end with the message last. A base64 payload
    itself never contains a colon (not in the alphabet), so splitting on the
    last one in the line can never cut a real payload in half -- at worst, on
    a line whose actual message also happens to end in something colon-shaped,
    it hands _decode_log_payload() a payload that is not valid base64, and
    that returns None right back.
    """
    index = line.rfind(":")
    if index == -1:
        return line, None
    return line[:index + 1], line[index + 1:]


def _looks_like_base64(text):
    """Structural check only: right alphabet, right length, padding only at the end.

    Not sufficient on its own -- see _decode_log_payload() for the round-trip
    and sensible-text checks that actually decide whether to touch the line.
    This exists to reject non-candidates cheaply (most log messages: instant,
    on the alphabet check alone) before spending a decode attempt on them.
    """
    if not text or len(text) % 4 != 0:
        return False
    if any(ch not in _BASE64_ALPHABET for ch in text):
        return False
    stripped = text.rstrip("=")
    if "=" in stripped or len(text) - len(stripped) > 2:
        return False
    return bool(stripped)


def _is_sensible_text(text):
    """Printable, human-plausible text -- not binary noise that merely happens
    to be valid UTF-8.

    Small binary payloads round-trip as valid UTF-8 by chance often enough
    that "decodes as UTF-8" alone is not "was actually text" (see this
    module's tests: base64 of six arbitrary control bytes decodes as valid
    UTF-8 every time, and is not a note anyone wrote). The ordinary control
    characters a person's own multi-line note might contain -- newline,
    carriage return, tab -- are allowed; anything else non-printable is not.
    """
    if not text.strip():
        return False
    return all(ch in "\n\r\t" or ch.isprintable() for ch in text)


def _decode_log_payload(payload):
    """A candidate payload -> the decoded text, or None if it is not
    unambiguously base64.

    "Unambiguous" is all four of:

    - structurally base64 (_looks_like_base64): right alphabet, right length,
      valid padding;
    - decodes cleanly (base64.b64decode(..., validate=True) raises nothing);
    - RE-ENCODES to exactly the original payload -- rules out anything
      validate=True tolerates without it actually being canonical base64;
    - the decoded bytes are themselves sensible text (_is_sensible_text): valid
      UTF-8, and printable.

    Any one of these failing returns None, and the caller (decode_log_line)
    leaves the line exactly as it came. This is intentionally stricter than
    "does base64.b64decode accept it" -- that alone accepts plenty of ordinary
    short words (see this module's tests) that are not base64 at all.
    """
    text = payload.strip()
    if not _looks_like_base64(text):
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    if base64.b64encode(raw).decode("ascii") != text:
        return None
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not _is_sensible_text(decoded):
        return None
    return decoded


def decode_log_line(line):
    """One raw device-log line from Talk2M -> the same line with its message
    payload decoded, when that payload is unambiguously base64.

    Splits on the last colon (_split_log_payload) and hands the tail to
    _decode_log_payload(); when that comes back None -- not base64 at all, or
    base64-shaped but not confirmed to actually BE base64 text -- the line is
    returned completely unchanged, character for character. Never raises:
    anything this cannot confidently decode is exactly as safe to leave alone
    as a line this project already trusted to be plain text.
    """
    if not isinstance(line, str):
        return line
    prefix, payload = _split_log_payload(line)
    if payload is None:
        return line
    decoded = _decode_log_payload(payload)
    if decoded is None:
        return line
    return prefix + decoded


def log_block(device_id, block):
    """A LogLinesBlock from Talk2M -> the shape every front end gets.

    `lines` are raw strings from Talk2M, with one adjustment: decode_log_line()
    runs on each one, so a message Talk2M base64-encoded (see this module's own
    note above _BASE64_ALPHABET) reads as what was actually typed rather than
    as gibberish. Deliberately NOT otherwise parsed into fields here: eCatcher's
    own parser (src/ecatcher's LogToEntries.convertLine) reads a line as
    "<ISO-8601 UTC timestamp> <CATEGORY>:<ENTITY>:...:<message>", where an
    entity is DEV<id>/USR<id>/ACC<id>/POO<id>/GRP<id> -- but that grammar has
    not been checked against a live account, and a parser built on an unverified
    format would silently mangle the one thing a person actually wants to read.
    Raw text (once decoded) is honest; structure can come later, once the
    format is confirmed.

    `rawLines` carries the exact strings Talk2M sent, undecoded -- the original
    is never discarded, only ever added to: a future bug in the decode heuristic
    must not be a second way to lose what is actually in the account's log.

    `code` and `message` come straight through because eCatcher itself gates on
    them (it only trusts `lines` when code == 0), so a caller has to be able to
    see a partial answer for what it is. Anything Talk2M has never been observed
    to send degrades to the empty reading rather than raising -- same rule as
    _last_seen and _connected_users.
    """
    block = block if isinstance(block, dict) else {}
    lines = block.get("lines")
    raw_lines = ([line for line in lines if isinstance(line, str)]
                 if isinstance(lines, (list, tuple)) else [])
    code = block.get("code")
    return {
        "deviceId": device_id,
        "lines": [decode_log_line(line) for line in raw_lines],
        "rawLines": raw_lines,
        "moreData": bool(block.get("moreData")),
        "startIndex": block.get("startIndex") or "",
        "endIndex": block.get("endIndex") or "",
        "code": code if isinstance(code, int) and not isinstance(code, bool) else 0,
        "message": block.get("message") or "",
    }


def _fetch_log_categories(api):
    """The account's own log categories, best effort, keyed to nothing.

    Same contract as _fetch_firmware: role-gated like everything else this
    account may not be an admin for, one job, and no per-key fault slot to fall
    into -- so ANY failure degrades to [], never raises. An empty list is a
    usable answer here (addLogLine accepts no categories at all), which is why
    this can degrade quietly where a read of the log itself cannot.

    Takes no token: Informations.getLogCategoryList has no arguments at all
    (see src/xmlrpc-client's Commons/impl/InformationsImpl.java).
    """
    try:
        categories = api._call(api.api("Informations").getLogCategoryList)
    except Exception:
        return []
    return log_categories_of(list(categories) if isinstance(categories, (list, tuple)) else [])


def idle_status():
    """The status every backend reports when nothing is connected.

    One schema, always the same keys, so a front-end never has to ask which
    backend it is holding or how far through login it got. Matches
    ConnectSession.status().
    """
    return {
        "state": State.IDLE,
        "device": None,
        "gateway": None,
        "ifname": None,
        "vpnIp": None,
        "routes": [],
        "routeMode": "none",
        "conflict": None,
        "since": None,
    }


class Backend(abc.ABC):
    # True when a tunnel this backend opens is held in this process, and so is
    # gone the moment this process exits -- governs whether `connect` must
    # block until told to stop, or can simply return once the tunnel is up.
    owns_tunnel = True

    @abc.abstractmethod
    def login(self, account, user, password, sms_code=None, send_sms=False):
        """-> LoginResult."""

    @abc.abstractmethod
    def fleet(self):
        """-> list of fleet rows."""

    @abc.abstractmethod
    def connect(self, device_id):
        """-> status dict."""

    @abc.abstractmethod
    def disconnect(self):
        """Tear the tunnel down. Idempotent."""

    @abc.abstractmethod
    def status(self):
        """-> status dict."""

    @abc.abstractmethod
    def stats(self):
        """-> connection statistics dict. Same keys in every state."""

    @abc.abstractmethod
    def logs(self, limit=200):
        """-> recent Events, oldest first."""

    @abc.abstractmethod
    def device_log(self, device_id, limit=DEVICE_LOG_LINES):
        """-> Talk2M's logbook for one device, as log_block() shapes it.

        Not logs(): that is this client's own connect-event stream, held in
        memory and gone when the session ends. This is the account's permanent,
        server-side record of what was done at a site, shared by everyone on
        the account and by eCatcher.
        """

    @abc.abstractmethod
    def add_device_log(self, device_id, message, categories=()):
        """Write one line to a device's logbook. -> the nothing_written() shape.

        THE ONLY WRITE THIS PROJECT MAKES. It must only ever run because a
        person typed something and confirmed it: no caller may synthesise a
        message, and an empty or non-text one writes nothing at all (see
        log_message). There is no way to delete or edit a line afterwards.
        """

    @abc.abstractmethod
    def log_categories(self):
        """-> the log categories this account defines, as a list of strings.

        Never a hardcoded list: it is whatever Informations.getLogCategoryList
        answers. [] is a legitimate answer, and is also what a role-gated
        refusal degrades to.
        """

    @abc.abstractmethod
    def subscribe(self, callback):
        """Call callback(Event) for every event from now on."""

    @abc.abstractmethod
    def dump(self, **kwargs):
        """-> the full API dump as a dict."""

    @abc.abstractmethod
    def logout(self):
        """Disconnect if connected, then end the Talk2M session."""

    @abc.abstractmethod
    def release(self):
        """Release this client's use of the backend, without necessarily ending the session.

        For a backend that lives only in this process, that is the same thing as
        logout() -- there is nobody else who could keep using the session once this
        process lets go of it. For a backend fronting a shared daemon, it is not:
        the session, and any tunnel it holds, belongs to the daemon and outlives
        this call. Every command must call this on its way out; only the explicit
        `logout` subcommand should call logout() through here.
        """


class DirectBackend(Backend):
    """Everything in this process. Needs root to connect."""

    owns_tunnel = True  # holds the openvpn child itself

    def __init__(self, server=None, api_factory=None, session_factory=None, clock=time.monotonic):
        factory = api_factory or (lambda srv: Talk2M(srv) if srv else Talk2M())
        self._api = factory(server)
        self._session_factory = session_factory or ConnectSession
        self._session = None
        self._subscribers = []
        self._log = collections.deque(maxlen=LOG_LIMIT)
        self._account = None
        self._user = None
        # None = not fetched for this session yet; a dict (possibly {}, on total
        # failure -- see _fetch_firmware) once it has been. Populated lazily, by
        # whichever of login() or fleet() needs it first, and reused for the rest
        # of the session -- see _ensure_firmware's own docstring for why.
        self._firmware = None
        # Same lifecycle as self._firmware above, for the same reason: an
        # account's log categories do not change during a session, so they are
        # fetched once, lazily, and dropped by login()/logout(). None = not
        # fetched yet; a list (possibly [], on a role-gated refusal -- see
        # _fetch_log_categories) once it has been.
        self._log_categories = None
        # Same lifecycle again, for the ids that show up in connectedUsers:
        # which of them need a name is fixed by the DeviceConnectionInfos
        # snapshot fleet_rows() already reads off self._api.startup, so this is
        # resolved once, lazily, and dropped by login()/logout(). None = not
        # fetched yet; a dict (possibly {}, on a role-gated refusal, or simply
        # because nobody has anything connected -- see _fetch_users) once it
        # has been.
        self._users = None
        # UNLIKE _firmware/_log_categories/_users above: this is not "fetch once
        # per session", it is "fetch again after CONNECTION_INFO_TTL seconds" --
        # see that constant's own comment for why the live half of a fleet row
        # cannot be cached for the session the way the static/rarely-changing
        # caches above are. self._clock() at the last successful-or-attempted
        # refresh; None before login/fleet has ever run one, which always forces
        # the next _refresh_connections() to run regardless of the TTL.
        self._connections_fetched_at = None
        # Injectable so tests can advance "time" deterministically instead of
        # sleeping real seconds to observe CONNECTION_INFO_TTL -- same reasoning
        # as FakeBackend's own `clock` parameter. time.monotonic(), not
        # time.time(): this only ever measures an elapsed interval, and must
        # never be confused by a wall-clock step (NTP, DST, a VM pause).
        self._clock = clock
        self._sampler = stats_module.Sampler()
        # The daemon shares one DirectBackend across every client thread, and
        # Sampler.sample() mutates its baseline (self._last) without any
        # locking of its own. Guards only the sampler call itself -- never
        # probe_rtt, which shells out to `ping` and can block for up to a
        # second; holding a lock across that would serialize every stats()
        # caller behind one subprocess, the same invariant already hard-won
        # elsewhere in this codebase (never hold a lock across a blocking
        # backend call).
        self._sampler_lock = threading.Lock()

    # -- events

    def _emit(self, event):
        self._log.append(event)
        for callback in list(self._subscribers):
            callback(event)

    def subscribe(self, callback):
        self._subscribers.append(callback)

    def logs(self, limit=200):
        return list(self._log)[-limit:]

    # -- session

    def login(self, account, user, password, sms_code=None, send_sms=False):
        if self._session is not None and self._session.status()["state"] != State.IDLE:
            if (account, user) == (self._account, self._user):
                # Re-attach. Replacing the session would orphan the tunnel it holds:
                # openvpn still running, routes still installed, and Talk2M never
                # told to disconnect the device. Goes through self.fleet() (not a
                # direct fleet_rows() call) so a re-attach gets the same live
                # connection refresh an ordinary fleet() call would.
                return LoginResult("ok", self.fleet(), None, self._api.user_id)
            raise Talk2MError(
                "a tunnel is already up as %s" % self._user,
                fault=Fault(None, "SessionBusy", "a tunnel is already up as %s" % self._user,
                            "disconnect it before logging in as someone else", ""))
        if self._api.token:
            # Reachable when the tunnel went idle on its own -- openvpn exited, or a
            # plain disconnect() -- while the Talk2M session token was still live.
            # Logging in again would just overwrite self._api.token, leaking the old
            # one against the account's session quota instead of closing it first.
            self._api.logout()
        # A fresh login invalidates any firmware/users/connections this backend
        # cached for whoever was logged in before -- reachable above (the "went
        # idle on its own" branch just above logs a *different* account back in
        # without ever going through logout(), which is the usual place this
        # gets cleared).
        self._firmware = None
        self._log_categories = None
        self._users = None
        self._connections_fetched_at = None
        info = self._api.login(user, password, account, sms_code=sms_code, send_sms=send_sms)
        two_step = info.get("twoStepAuthenticationInfo")
        if two_step:
            return LoginResult("two_step_required", [], two_step)
        self._account, self._user = account, user
        self._session = self._session_factory(self._api, on_event=self._emit)
        # StartupInfo IS a fresh DeviceConnectionInfos snapshot (that is the
        # whole bug this task fixes: it was the only time this ever got
        # refreshed). Stamping the clock here, before the first fleet() call,
        # means that call reuses it instead of spending a redundant round trip
        # asking Talk2M for what it was just told a moment ago.
        self._connections_fetched_at = self._clock()
        return LoginResult("ok", self.fleet(), user_id=self._api.user_id)

    def _require_session(self):
        if self._session is None:
            raise not_logged_in()
        return self._session

    def _ensure_firmware(self):
        """This session's firmware map, fetching it once if nobody has yet.

        Firmware barely changes and both calls behind it (see _fetch_firmware)
        are fleet-wide, so fetching again on every fleet() would double this
        backend's round trips to Talk2M for something that almost never has
        anything new to say. Cached for the life of the session; login() and
        logout() are what reset self._firmware to None again, not this method.
        """
        if self._firmware is None:
            device_ids = [d["id"] for d in (self._api.startup or {}).get("deviceInfos") or []]
            self._firmware = _fetch_firmware(self._api, device_ids)
        return self._firmware

    def _ensure_users(self):
        """This session's id -> {"userName", "fullName"} map, resolving each id
        the first time it turns up holding a device.

        Only the ids that appear in connectedUserIds anywhere in this fleet's
        DeviceConnectionInfos are ever asked for (see _all_connected_user_ids)
        -- usually none, sometimes a handful, never the whole account's user
        list, and never `email` (see _fetch_users).

        Once per ID, NOT once per session, and that distinction is the bug this
        fixes. _ensure_firmware/_ensure_log_categories can resolve everything on
        their first call because they ask about the whole fleet at once; this
        one asks only about whoever happens to be connected, and _refresh_
        connections has since made that set live. A colleague who connects an
        hour into a session is an id the login snapshot never mentioned, so a
        map built once and never added to has no name for them -- and, since
        nothing re-reads it, still has none for the rest of the session. For
        the daemon that is as long as the tunnel stays up: the row reads "user
        366823" all day.

        An id is asked about at most once either way, so this cannot turn into
        a per-fleet() round trip -- the same "do not hammer a role-gated or
        flaky call" rule _refresh_connections/_fetch_firmware follow. That
        means recording the ones that came back with nothing (a role gate, an
        id Talk2M's own answer never mentioned) as a None entry rather than
        leaving them absent: absent reads as "not asked yet" and would ask
        again on every single call. The cost is that an id whose lookup failed
        keeps its raw id until the next login even if the failure was
        momentary -- the same trade every other best-effort fetch in this
        module already makes, and the old behaviour for every id.

        Reset by login()/logout(), not by this method.
        """
        if self._users is None:
            self._users = {}
        unresolved = _all_connected_user_ids(self._api.startup or {}) - set(self._users)
        if unresolved:
            fetched = _fetch_users(self._api, unresolved)
            for user_id in unresolved:
                self._users[user_id] = fetched.get(user_id)
        return self._users

    def _refresh_connections(self):
        """Refresh the live half of every fleet row -- connectionStatus, vpnIp,
        connectedUserIds, lastStatusDate -- in place on
        `self._api.startup["DeviceConnectionInfos"]`, short-cached by
        CONNECTION_INFO_TTL so a burst of fleet() calls (one GUI render, one
        poll tick) costs at most one round trip rather than one per call.

        This is the fix for "the fleet's live state is frozen at login":
        StartupInfo.DeviceConnectionInfos is a one-time snapshot taken at
        login and, before this, nothing ever asked Talk2M again -- `status`,
        `vpnIp`, `connectedUsers` and `lastSeen` in every fleet row stayed
        exactly what they were the instant this session logged in, however
        long the session then went on running.

        Deliberately mutates `self._api.startup` in place rather than
        threading a separate cache through fleet_rows(): fleet_rows() already
        reads `startup["DeviceConnectionInfos"]` and nothing else needs to
        change to pick this up. The STATIC half of a row -- name, sn,
        lanIp/subnetMask, description -- lives in `startup["deviceInfos"]`
        and is never touched here; those do not change between logins, and
        re-fetching them on this schedule would be wasted work for data that
        cannot have gone stale (see _ensure_firmware/_ensure_users for the
        opposite, session-long cache these two rarely-changing things get).

        On any failure -- a role gate, a timeout, a shape Talk2M has never
        been observed to send -- `startup["DeviceConnectionInfos"]` is left
        exactly as it was: the fleet keeps coming back, built from the last
        known-good connection snapshot, rather than one flaky refresh taking
        the whole listing down. A caller cannot tell "just refreshed" apart
        from "refresh failed, showing the last good answer" from the row data
        alone -- fleet() has no per-row or per-call flag for that (the same
        trade every other best-effort fetch in this module already makes;
        see _fetch_firmware/_fetch_users/_fetch_log_categories).
        """
        now = self._clock()
        if (self._connections_fetched_at is not None
                and now - self._connections_fetched_at < CONNECTION_INFO_TTL):
            return
        device_ids = [d["id"] for d in (self._api.startup or {}).get("deviceInfos") or []]
        # Stamped before the call, success or failure alike: a failure must not
        # retry on every single fleet() call while it persists (the same "do
        # not hammer a role-gated or flaky call" rule _fetch_firmware/
        # _fetch_users/_fetch_log_categories already follow), and an empty
        # fleet has nothing to ask for at all.
        self._connections_fetched_at = now
        if not device_ids:
            return
        try:
            infos = self._api.device_connection_infos(device_ids)
        except Exception:
            return
        if isinstance(infos, list):
            self._api.startup["DeviceConnectionInfos"] = infos

    def fleet(self):
        self._require_session()
        self._refresh_connections()
        return fleet_rows(self._api.startup, self._ensure_firmware(),
                          self._api.user_id, self._ensure_users())

    # -- the device logbook

    def _device_id(self, device_id):
        """A name or an id -> the id Talk2M wants, or a refusal.

        Resolved against this session's own StartupInfo, which means a name that
        is not in this account's fleet never reaches getLogLines and -- much more
        importantly -- never reaches addLogLine. A typo cannot post a permanent
        note to a stranger's device.
        """
        return self._api.find_device(device_id)["id"]

    def device_log(self, device_id, limit=DEVICE_LOG_LINES):
        self._require_session()
        resolved = self._device_id(device_id)
        # eCatcher's own call shape (src/ecatcher's Ewon.getEwonLog): a device
        # LIST holding one id, no category filter, an empty fromIndex, and a
        # NEGATIVE count -- which is how this API spells "the last N lines".
        # -max(1, ...) so a zero or already-negative limit arriving from a
        # socket frame still means that, and can never flip the walk forwards
        # into the oldest lines in the log.
        count = -max(1, abs(int(limit)))
        block = self._api._call(self._api.api("Device").getLogLines,
                                self._api.token, [resolved], [], "", count)
        return log_block(resolved, block)

    def add_device_log(self, device_id, message, categories=()):
        """The one write. See Backend.add_device_log and this module's logbook note.

        Deliberately has no retry and no fallback: a failure raises, once, and
        the caller reports it. Retrying a write to a log nothing can delete is
        how one note quietly becomes two.

        `categories` wins outright when the caller named any -- see
        log_categories_of(). When it did not, this defaults to
        default_log_category(), confirmed (where a role permits reading it)
        against this session's own log_categories() rather than guessed blind
        -- and NEVER falls through to calling addLogLine with an empty
        categoryList, which is the exact bug that got a real note
        base64-encoded and filed as INFO on this account (see this task, and
        decode_log_line() for the read-side half of the fix).

        Fetching the default is deferred until after `resolved` below on
        purpose: an unknown device must still reach zero Talk2M calls at all,
        the same guarantee _device_id's own docstring makes, and asking for
        this session's categories first would spend one just to then refuse.
        """
        self._require_session()
        text = log_message(message)
        if not text:
            # Refused before anything else happens -- no device lookup, no
            # token read, and above all no call.
            return nothing_written()
        resolved = self._device_id(device_id)
        chosen = log_categories_of(categories)
        if not chosen:
            chosen = default_log_category(self._ensure_log_categories())
        self._api._call(self._api.api("Device").addLogLine,
                        self._api.token, resolved, chosen, text)
        return {"written": True, "deviceId": resolved,
                "message": text, "categories": chosen}

    def _ensure_log_categories(self):
        """This session's log categories, fetching them once if nobody has yet.

        Cached exactly like _ensure_firmware, including caching a failed fetch's
        [] -- a role-gated refusal is not going to start succeeding mid-session,
        and re-asking on every render would cost a round trip per poll to learn
        the same "no".
        """
        if self._log_categories is None:
            self._log_categories = _fetch_log_categories(self._api)
        return self._log_categories

    def log_categories(self):
        self._require_session()
        return list(self._ensure_log_categories())

    def connect(self, device_id):
        status = self._require_session().connect(device_id)
        # Forces the next fleet() to refresh regardless of CONNECTION_INFO_TTL:
        # THIS session just changed the account's connection state (Talk2M's
        # connectDevice ran, inside .connect() above), and the whole point of
        # this task is that a device we just connected to must show up "held
        # by us" the moment fleet() is next called -- not up to
        # CONNECTION_INFO_TTL seconds later. The TTL exists to bound staleness
        # from changes made elsewhere (another user, another session on this
        # account); a change this session made itself is never worth delaying.
        self._connections_fetched_at = None
        return status

    def disconnect(self):
        if self._session is not None:
            self._session.disconnect()
            self._connections_fetched_at = None  # see connect()'s own comment

    def status(self):
        return self._session.status() if self._session is not None else idle_status()

    def stats(self):
        status = self.status()
        if status["state"] != State.CONNECTED:
            with self._sampler_lock:
                self._sampler.reset()
            return stats_module.idle_stats()
        with self._sampler_lock:
            sample = self._sampler.sample(status["ifname"])
        if sample["ifname"] is not None:
            sample["rtt"], sample["loss"] = stats_module.probe_rtt(status["gateway"])
        return sample

    def dump(self, **kwargs):
        self._require_session()
        return dump_module.collect(self._api, account=self._account, user=self._user, **kwargs)

    def logout(self):
        self.disconnect()
        self._api.logout()
        self._session = None
        # Invalidated, not carried into whatever session comes next -- a fresh
        # login() re-fetches rather than handing a new (possibly different)
        # account a stranger's firmware map, log categories, holder names, or
        # connection state.
        self._firmware = None
        self._log_categories = None
        self._users = None
        self._connections_fetched_at = None

    def release(self):
        # This session belongs to this process; nobody else could use it once we
        # let go, so abandoning the token instead of logging out would just leak
        # it against the account's session quota.
        self.logout()


# This session's own Talk2M user id in fake mode -- matches the user_id every
# FakeBackend.login() call below returns, and is what OVEN-12's own
# connectedUsers entry (see FAKE_DEVICES) resolves "isMe" True against, so the
# "held by us" case has something real to render.
FAKE_USER_ID = 77

# Stands in for what a real User.getInfos(token, [ids]) would answer for the
# ids that show up in FAKE_DEVICES' connectedUsers (see backend._fetch_users)
# -- userName/fullName only, the same two fields _fetch_users itself ever
# keeps; no email here either. 93841 (LINE-3's holder) is deliberately left
# out: its name must stay unresolved, so the "Talk2M never told us who that
# is" path renders in the CLI and the GUI without needing a fault injected.
FAKE_USER_DIRECTORY = {
    FAKE_USER_ID: {"userName": "adk", "fullName": "Ann De Keyser"},
    58204: {"userName": "jpeeters", "fullName": "Jan Peeters"},
}

FAKE_DEVICES = [
    # lastSeenAge is in seconds, relative to __init__'s clock reading (self._clock),
    # not baked into a fixed timestamp -- so the demo stays believable ("3m", "6d",
    # ...) no matter when this runs, the same reason FakeBackend.stats() computes
    # its traffic numbers off elapsed time rather than a canned constant. It is
    # resolved to an ISO string once, at construction, and held fixed after that --
    # a real backend's lastSeen is only as fresh as the last login's StartupInfo
    # snapshot, so two fleet() calls a moment apart must agree exactly.
    #
    # connectedUsers spreads across the three cases a holder can be in: PUMP-7
    # is held by someone else with a resolvable name (58204, Jan Peeters --
    # see FAKE_USER_DIRECTORY), OVEN-12 is held by us (FAKE_USER_ID, so its
    # isMe comes back True), and LINE-3 is held by an id FAKE_USER_DIRECTORY
    # deliberately does not name, so "unknown holder" has something real to
    # render too. MACHINE-042 and DRYER-2 stay free -- MACHINE-042 in
    # particular, since it is the device most existing tests connect() to,
    # and a device already "held" would be a confusing thing to also connect
    # to in a demo.
    #
    # firmware/firmwareStatus mirror what _fetch_firmware would hand fleet_rows()
    # after a real pair of Firmwares calls -- status is DeviceFirmwareStatus's own
    # numbering (Commons/types/DeviceFirmwareStatus.java: 1 up to date, 2 security
    # issues, 3 not supported, 4 unknown), and statusText is written the way HMS's
    # own wording reads, not invented here. PUMP-7 is the one canned device with a
    # security upgrade pending, so that path renders in the CLI and the GUI without
    # touching a real account; OVEN-12 is the one with firmware left at None -- the
    # "the calls ran but never mentioned this device" case _firmware_fields()
    # collapses to the same unknown status as a total fetch failure.
    {"id": 1, "name": "MACHINE-042", "sn": "1904-0031", "description": "Filling line 1",
     "lanIp": "192.168.77.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": 180, "connectedUsers": [],
     "firmware": "13.2s0", "firmwareStatus": {"status": 1, "statusText": "Up to date",
                                              "securityUpgradeAvailable": False}},
    {"id": 2, "name": "PUMP-7", "sn": "1904-0032", "description": "Transfer pump",
     "lanIp": "192.168.7.1", "subnetMask": "255.255.255.0", "online": False,
     "lastSeenAge": 6 * 86400, "connectedUsers": [58204],
     "firmware": "10.2s0", "firmwareStatus": {"status": 2, "statusText": "Security update available",
                                              "securityUpgradeAvailable": True}},
    {"id": 3, "name": "LINE-3", "sn": "1811-0007", "description": "Packaging",
     "lanIp": "192.168.3.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": 45, "connectedUsers": [93841],
     "firmware": "13.2s0", "firmwareStatus": {"status": 1, "statusText": "Up to date",
                                              "securityUpgradeAvailable": False}},
    {"id": 4, "name": "OVEN-12", "sn": "2001-0114", "description": "Curing oven",
     "lanIp": "192.168.12.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": 4 * 3600, "connectedUsers": [FAKE_USER_ID],
     "firmware": None, "firmwareStatus": {"status": None, "statusText": None,
                                          "securityUpgradeAvailable": None}},
    # Deliberately on a network a laptop is likely to be on, so the host-route
    # fallback has something to trigger on in the GUI. lastSeenAge is None --
    # Talk2M does not guarantee lastStatusDate is populated for every device,
    # and a fake that always filled it in would let that assumption go
    # unchecked until a real account disagreed.
    {"id": 5, "name": "DRYER-2", "sn": "2001-0115", "description": "Dryer, on a colliding LAN",
     "lanIp": "192.168.1.1", "subnetMask": "255.255.255.0", "online": True,
     "lastSeenAge": None, "connectedUsers": [],
     "firmware": "9.1", "firmwareStatus": {"status": 3, "statusText": "Firmware update not supported",
                                           "securityUpgradeAvailable": False}},
]

# The canned logbook, keyed by device id. Written in the grammar eCatcher's own
# parser reads (src/ecatcher's LogToEntries.convertLine):
#
#   <ISO-8601 UTC timestamp> <CATEGORY>:<ENTITY>:...:<message>
#
# where an entity is DEV<id>/USR<id>/ACC<id>/POO<id>/GRP<id>, and a line a person
# left behind (rather than one Talk2M generated) has a message starting "LOG>"
# (LogEntry.isALogbookEntry). The categories are the ones eCatcher itself uses:
# USERLOG/OPERATORLOG/ADMINLOG for messages people leave, USER_EWON_CONNECTION
# and EWONSTATUS for the traffic Talk2M writes on its own
# (model/LogAccountCategoryEnum.java). Most of this has NOT been checked
# against a live account -- see log_block()'s docstring on why the lines stay
# raw -- so the point of these is to be shaped like the real thing, not to be
# it. LINE-3's last line is the one exception: see its own comment below.
#
# MACHINE-042 carries the variety: three categories, an entry long enough to
# force any renderer to wrap or ellipsise (eCatcher's own logbook line truncates
# at 100 characters), and a multi-line one. PUMP-7 has a short history, LINE-3
# machine-generated traffic plus the one real line this project has, and
# OVEN-12/DRYER-2 nothing at all -- a device whose log is simply empty is the
# common case and needs rendering too.
FAKE_DEVICE_LOG = {
    1: [
        "2026-08-19T07:41:02 EWONSTATUS:DEV1:eWON Status ONLINE",
        "2026-08-19T08:03:55 USER_EWON_CONNECTION:DEV1:USR77:User [bob] connected to eWON",
        "2026-08-19T09:12:44 USERLOG:DEV1:USR77:LOG>swapped the PLC battery (BR2032) and "
        "re-ran the filler calibration; counter 1 was 4 units light on every cycle, which "
        "is what the operator had been reporting since Monday. Left the old battery taped "
        "to the inside of the cabinet door.",
        "2026-08-27T13:20:09 OPERATORLOG:DEV1:USR58204:LOG>filler still stops on a full "
        "hopper about once a shift.\nNo alarm on the HMI when it happens.",
        "2026-09-02T06:55:31 ADMINLOG:DEV1:USR77:LOG>firmware left at 13.2s0 on purpose "
        "until the line is idle at the weekend",
    ],
    2: [
        "2026-07-04T11:02:18 EWONSTATUS:DEV2:eWON Status OFFLINE",
        "2026-07-04T11:44:50 USERLOG:DEV2:USR58204:LOG>transfer pump seals replaced, "
        "pressure back to 4.2 bar",
    ],
    3: [
        "2026-09-01T05:30:00 EWONSTATUS:DEV3:eWON Status ONLINE",
        "2026-09-01T05:30:41 USER_EWON_CONNECTION:DEV3:USR77:User [bob] disconnected from eWON",
        # The one line in this whole fixture that is not invented -- the real
        # shape Talk2M answered with for a note this project itself wrote
        # before this task's fix (see default_log_category() and
        # decode_log_line()): `catchfree disconnect --note "Test"` reached
        # addLogLine with an EMPTY categoryList (the bug), and the account's
        # log grew this line back. It differs from every other line here in
        # four ways: no "LOG>" marker, USR before DEV (elsewhere in this
        # fixture, following eCatcher's own parser, it is DEV first), "INFO: "
        # with a space after the colon where every other category here has
        # none, and a literal trailing "GMT" on the timestamp. Only the tail
        # from "GMT" onward was actually captured -- what precedes it was NOT
        # observed, so "2026-09-05T14:22:01" is a guess in the same ISO shape
        # as the rest of this fixture, not a confirmed one. VGVzdA== is "Test"
        # in base64 -- see decode_log_line(), which this line exists to exercise.
        "2026-09-05T14:22:01 GMT INFO: USR197443:DEV2453227:VGVzdA==",
    ],
}

_FAKE_LOG_CATEGORIES = ["USERLOG", "OPERATORLOG", "ADMINLOG",
                        "USER_EWON_CONNECTION", "EWONSTATUS"]

_FAKE_STEP_MESSAGES = {
    "endpoint": ("Choosing a VPN endpoint", "client.vpn12.talk2m.com:1194/udp"),
    "tunnel": ("Bringing the tunnel up", "tap0 = 10.219.12.44"),
    "registered": ("Waiting for Talk2M to see the tunnel", "Talk2M sees the tunnel"),
    "device": ("Connecting the device", "the device is at 10.219.12.30"),
    "route": ("Routing the machine LAN", "routed"),
}

_FAKE_FAILURES = {
    "endpoint": "no UDP/TCP endpoint on vpn12; the 443/NAP fallback needs stunnel",
    "tunnel": "openvpn exited during startup (rc=1)",
    "registered": "Talk2M never reported our user tunnel as online",
    "device": "The Ewon is offline.",
    "route": "route add failed: RTNETLINK answers: File exists",
}


class FakeBackend(Backend):
    """Canned data and a simulated tunnel.

    Exists so the GUI can be built, demoed and screenshotted without a Talk2M
    account -- and so failure states can be looked at on demand instead of
    waiting for production to produce one.
    """

    owns_tunnel = True  # simulates one in this process

    def __init__(self, delay=0.0, fail_at=None, devices=None, clock=time.time):
        self._delay = delay
        self._fail_at = fail_at
        self._devices = [dict(device) for device in (devices or FAKE_DEVICES)]
        # Baked in once, against the clock at construction time, rather than
        # recomputed on every fleet() call: a real backend's lastSeen is only
        # as fresh as the StartupInfo snapshot from the last login, so it does
        # not drift between two fleet() calls a moment apart either. Baking it
        # per-call instead produced a fresh microsecond-precision string every
        # time and broke bridge.py's snapshot(), which compares two fleet()
        # calls for equality.
        now = clock()
        for device in self._devices:
            age = device.get("lastSeenAge")
            device["lastSeen"] = (
                None if age is None
                else datetime.datetime.fromtimestamp(
                    now - age, tz=datetime.timezone.utc).isoformat())
        self._subscribers = []
        self._log = collections.deque(maxlen=LOG_LIMIT)
        # Copied per instance, not shared: add_device_log() appends to it, and
        # a write in one test (or one demo session) must not show up in the next.
        self._device_log = {device["id"]: list(FAKE_DEVICE_LOG.get(device["id"]) or [])
                            for device in self._devices}
        self._logged_in = False
        self._sms_sent = False
        self._connected = None
        self._status = idle_status()
        self._account = None
        self._user = None
        self._clock = clock
        self._stats_base = None
        # Mirrors stats.Sampler's real contract: the first sample after a
        # connect has totals but no rate, because there is no baseline to
        # difference against yet. Tracked separately from _stats_base (which
        # only says "a connection is in progress") so a GUI built and tested
        # only against fake mode is still forced to handle the None case
        # before it ever touches a real tunnel.
        self._stats_sampled = False

    # -- events

    def _emit(self, event):
        self._log.append(event)
        for callback in list(self._subscribers):
            callback(event)

    def subscribe(self, callback):
        self._subscribers.append(callback)

    def logs(self, limit=200):
        return list(self._log)[-limit:]

    # -- session

    def login(self, account, user, password, sms_code=None, send_sms=False):
        if self._logged_in and self._status["state"] != State.IDLE:
            if (account, user) == (self._account, self._user):
                # Re-attach, mirroring DirectBackend: replacing what we're
                # holding would orphan the simulated tunnel.
                return LoginResult("ok", self.fleet(), user_id=FAKE_USER_ID)
            raise Talk2MError(
                "a tunnel is already up as %s" % self._user,
                fault=Fault(None, "SessionBusy", "a tunnel is already up as %s" % self._user,
                            "disconnect it before logging in as someone else", ""))
        if self._fail_at == "login" and not sms_code and not self._sms_sent:
            self._sms_sent = True
            return LoginResult("two_step_required", [], {
                "primaryPhoneNumberTail": "42",
                "remainingAttemptCount": 3,
                "isWrongTwoStepAuthenticationCode": False,
            })
        self._logged_in = True
        self._account, self._user = account, user
        return LoginResult("ok", self.fleet(), user_id=FAKE_USER_ID)

    def _require_login(self):
        if not self._logged_in:
            raise not_logged_in()

    def fleet(self):
        # Matches DirectBackend.fleet()'s own _require_session() call --
        # bridge.py's snapshot() probes exactly this ("does fleet() raise")
        # to discover a session it did not itself start, and a fake that
        # answered regardless of login would make that probe report "logged
        # in" for a FakeBackend nobody ever logged in to.
        self._require_login()
        rows = []
        for device in self._devices:
            connected = self._connected == device["id"]
            holder_ids = list(device.get("connectedUsers") or [])
            if connected and FAKE_USER_ID not in holder_ids:
                # This is what real fleet() rows must be able to show without a
                # re-login: connect() changed this session's own connection
                # state a moment ago, and that has to be visible on the very
                # next fleet() call -- the exact bug DirectBackend._refresh_connections
                # exists to fix (see this task). FAKE_USER_ID/us joins whatever
                # was already canned for the device (see FAKE_DEVICES) rather
                # than replacing it, so a device someone else is also holding
                # (not one of the canned devices today, but not ruled out
                # either) would show both.
                holder_ids = holder_ids + [FAKE_USER_ID]
            rows.append({
                "id": device["id"],
                "name": device["name"],
                "sn": device["sn"],
                "description": device["description"],
                "lanIp": device["lanIp"],
                "subnetMask": device["subnetMask"],
                "vpnIp": "10.219.12.30" if connected else None,
                "status": "online" if device["online"] else "offline",
                "lastSeen": device.get("lastSeen"),
                "connectedUsers": [_holder(uid, FAKE_USER_ID, FAKE_USER_DIRECTORY)
                                  for uid in holder_ids],
                "firmware": device.get("firmware"),
                "firmwareStatus": dict(device.get("firmwareStatus") or _unknown_firmware_status()),
            })
        return sorted(rows, key=lambda row: row["name"].lower())

    def _find_device(self, name_or_id):
        for device in self._devices:
            if str(device["id"]) == str(name_or_id) or device["name"] == name_or_id:
                return device
        raise Talk2MError("no device named %r in account Acme" % (name_or_id,))

    # -- the device logbook

    def device_log(self, device_id, limit=DEVICE_LOG_LINES):
        self._require_login()
        device = self._find_device(device_id)
        lines = self._device_log.get(device["id"]) or []
        count = max(1, abs(int(limit)))
        # The last `count` lines, and moreData when the log has more behind
        # them -- mirroring what a negative count means to the real API.
        return log_block(device["id"], {"lines": lines[-count:],
                                        "moreData": len(lines) > count,
                                        "startIndex": "0", "endIndex": str(len(lines)),
                                        "code": 0, "message": ""})

    def add_device_log(self, device_id, message, categories=()):
        # Mirrors DirectBackend.add_device_log: an explicit category wins
        # outright, and an unnamed one defaults through default_log_category()
        # rather than ever reaching a write with an empty categoryList -- see
        # that function's docstring and this module's logbook note for why.
        self._require_login()
        text = log_message(message)
        if not text:
            return nothing_written()
        device = self._find_device(device_id)
        chosen = log_categories_of(categories)
        if not chosen:
            chosen = default_log_category(_FAKE_LOG_CATEGORIES)
        # Rendered into the same grammar as the canned lines, so a front end
        # built against fake mode sees the round trip in the form it will
        # actually get back from Talk2M -- a written note is just another line.
        stamp = datetime.datetime.fromtimestamp(
            self._clock(), tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        self._device_log.setdefault(device["id"], []).append(
            "%s %s:DEV%d:USR77:LOG>%s" % (stamp, chosen[0], device["id"], text))
        return {"written": True, "deviceId": device["id"],
                "message": text, "categories": chosen}

    def log_categories(self):
        self._require_login()
        return list(_FAKE_LOG_CATEGORIES)

    def connect(self, device_id):
        self._require_login()
        if self._status["state"] != State.IDLE:
            raise Talk2MError("already connected to %s"
                              % (self._status["device"] or {}).get("name"))
        device = self._find_device(device_id)

        self._status = dict(idle_status(), state=State.CONNECTING, device=dict(device))

        for step in STEPS:
            start_message, ok_message = _FAKE_STEP_MESSAGES[step]
            self._emit(Event(step, "start", start_message))
            time.sleep(self._delay)
            if self._fail_at == step:
                self._emit(Event(step, "fail", _FAKE_FAILURES[step]))
                self._connected = None
                self._status = idle_status()
                raise Talk2MError(_FAKE_FAILURES[step])
            if step == "device" and not device["online"]:
                # Mirrors DirectBackend/ConnectSession: connectDevice is the
                # call an offline Ewon actually refuses -- real Talk2M's own
                # EwonOffline/DeviceNotOnline fault, see errors.FAULTS -- and
                # it happens at exactly this step, after endpoint/tunnel/
                # registered have already succeeded, not as a pre-check
                # before the sequence even starts. Before this fix, a fake
                # fleet row correctly marked "offline" (fleet_rows()'s own
                # STATUS_NAMES, driven by this same device["online"] flag --
                # see fleet() above) could still be connect()ed to without
                # complaint: a fixture telling a story the real backend would
                # never tell, since DirectBackend always fails here for real.
                # Both front ends already grey out Connect for an offline
                # row, which is exactly why nothing exercised this path
                # until a test asked for it directly -- three other bugs
                # this week came from a fixture diverging from the real
                # account this way; this was the fourth waiting to happen.
                fault = describe_fault(
                    None, "biz.ewon.talk2m.exception.EwonOffline: device is not reachable")
                self._emit(Event(step, "fail", fault.message))
                self._connected = None
                self._status = idle_status()
                raise Talk2MError(fault.message, fault=fault)
            self._advance(step, device)
            if step == "route":
                ok_message = self._route_message(device)
            self._emit(Event(step, "ok", ok_message))

        # device["id"] (the resolved int), NOT the device_id argument: a caller
        # may connect by name or by a string id (see _find_device, and
        # test_connect_accepts_a_name_or_an_id_like_the_real_client below --
        # this is the daemon's real call path, not a hypothetical one), and
        # fleet()'s own `connected = self._connected == device["id"]` check
        # compares against the resolved int. Storing the raw argument here used
        # to make fleet() silently fail to notice a connection made by name --
        # vpnIp/status/connectedUsers all stayed as if nothing was connected.
        self._connected = device["id"]
        self._status = dict(self._status, state=State.CONNECTED, since=time.time())
        return self._status

    def _advance(self, step, device):
        """Fill in what each step produces, as the real session's _publish does."""
        if step == "tunnel":
            self._status = dict(self._status, ifname="tap0", vpnIp="10.219.12.44")
        elif step == "device":
            self._status = dict(self._status, gateway="10.219.12.30")
        elif step == "route":
            self._status = dict(self._status, **self._route_fields(device))

    @staticmethod
    def _collides(device):
        """The one canned device deliberately parked on a laptop-shaped subnet."""
        return device["lanIp"].startswith("192.168.1.")

    def _route_fields(self, device):
        lan = "%s.0/24" % device["lanIp"].rsplit(".", 1)[0]
        if self._collides(device):
            return {"routes": ["%s/32" % device["lanIp"]], "routeMode": "hosts",
                    "conflict": lan}
        return {"routes": [lan], "routeMode": "subnet", "conflict": None}

    def _route_message(self, device):
        fields = self._route_fields(device)
        if fields["routeMode"] == "hosts":
            return "%s overlaps a network you are already on; routed 1 host instead" % fields["conflict"]
        return "%s via 10.219.12.30" % fields["routes"][0]

    def disconnect(self):
        self._connected = None
        self._status = idle_status()

    def status(self):
        return dict(self._status)

    def stats(self):
        status = self.status()
        if status["state"] != State.CONNECTED:
            self._stats_base = None
            self._stats_sampled = False
            return stats_module.idle_stats()
        if self._stats_base is None:
            self._stats_base = self._clock()
        # A plausible idle-ish industrial link, so the GUI has something with
        # shape to render: steady trickle, occasional burst, 4G-ish latency.
        elapsed = max(0.0, self._clock() - self._stats_base)
        rx = int(4096 + elapsed * 2600)
        tx = int(1024 + elapsed * 700)
        have_baseline = self._stats_sampled
        sample = stats_module.idle_stats()
        sample.update({
            "ifname": status["ifname"],
            "rxBytes": rx,
            "txBytes": tx,
            "rxPackets": int(rx / 512),
            "txPackets": int(tx / 256),
            "rxDropped": 0,
            "txDropped": 0,
            "rxRate": 2600.0 if have_baseline else None,
            "txRate": 700.0 if have_baseline else None,
            "rtt": 38.5 + (elapsed % 7),
            "loss": 0.0,
        })
        self._stats_sampled = True
        return sample

    def dump(self, **kwargs):
        return {
            "meta": {"account": "Acme", "user": "bob", "deviceCount": len(self._devices),
                     "source": "FakeBackend"},
            "session": {"userCertificate": {"_redacted": "contains the VPN private key (pvk)"}},
            "devices": self._devices,
        }

    def logout(self):
        # Guarded rather than unconditional: main()'s `finally: backend.release()`
        # runs after every command, connect included, so a connect() this backend
        # itself refused (nothing here ever became CONNECTED) must not still
        # produce a disconnect() call on the way out -- the same "only tear down
        # what this invocation opened" rule Fix 1 applies to cmd_connect's own
        # cleanup, applied here too since release() reaches disconnect() by a
        # different path.
        if self._status["state"] != State.IDLE:
            self.disconnect()
        self._logged_in = False

    def release(self):
        # Mirrors DirectBackend only while this fake stands in for a session that
        # lives in this process (owns_tunnel), where releasing it and ending it
        # are the same thing. A test double that flips owns_tunnel off to stand
        # in for something like ServiceBackend must mirror *that* instead: the
        # session, and any tunnel it holds, belong to someone else and outlive
        # this call, so there is nothing here to end.
        if self.owns_tunnel:
            self.logout()

"""Display helpers over the data every front end shows. Standard library only.

These all lived in `cli.py` until a second and a third front end wanted them.
That was tolerable while the tray borrowed two of them -- see the comment
`menu.py` used to carry -- and stopped being tolerable the moment the fleet
window wanted six: a GUI importing from the command line's own module is the
dependency arrow pointing the wrong way, and it is the kind of thing that
quietly becomes load bearing.

So they live here now, and the arrow points one way: `cli.py`,
`desktop/menu.py` and `desktop/fleet.py` all import from this module, and this
module imports nothing from any of them. It stays standard-library only for
the same reason `bridge.py` does -- the CLI ships as a zipapp and `catchfreed`
runs as root, and neither may grow a dependency because a window wanted a
formatter.

WHAT BELONGS HERE, and what does not. A helper belongs here when it turns one
piece of Talk2M data into text that means the SAME THING wherever it is shown
-- a byte count, a network address, a version. A helper does NOT belong here
just because two front ends both have one: the fleet's "last seen" is the
standing example, where the CLI's "3m" and the web UI's "3 minutes ago" are
deliberately different WORDINGS of one value, and forcing them into one string
would make both worse. The rule the whole project follows is that two front
ends may disagree about wording and may never disagree about the value; this
module is where the value is decided, not where the wording is centralised.

The three `holder` functions are the sharpest case of that. `holders_of` and
`headline_holder` answer "who has this device, and which one does a summary
name" -- structure, identical everywhere. `format_holders` answers "what does
the CLI's `held by` column say", which is the CLI's own wording ("you"), and
the fleet window words the same holder differently ("your other session") from
the same structure. Both readings are correct; only one of them is shared.
"""

import datetime
import ipaddress

# What a value nobody measured renders as. "-" and not "0": a counter that
# could not be read is not a counter that read zero, and an absent date is not
# "never seen". The web UI uses an em dash for the same idea; the difference is
# wording, not meaning (see the module docstring).
DASH = "-"


def format_bytes(value):
    """Human-readable byte count. `None` (not measured) renders as "-", never "0".

    The unit is chosen on the value rounded to the one decimal place actually
    printed, not on the raw float -- 1048575 bytes is 1023.999... KiB, and
    printing that unrounded would pick "KiB" and then display "1024.0 KiB",
    a magnitude that has already spilled into the next unit up.
    """
    if value is None:
        return DASH
    scaled = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if unit == "TiB" or round(scaled, 1) < 1024:
            return "%d B" % scaled if unit == "B" else "%.1f %s" % (scaled, unit)
        scaled /= 1024.0


def format_rate(value):
    return DASH if value is None else "%s/s" % format_bytes(value)


def format_last_seen(value, now=None):
    """`lastSeen` (an ISO-8601 string, or None) -> a short relative age.

    45s, 3m, 4h, 6d -- the coarsest unit that fits, floored. `None` -- absent
    from Talk2M, or a value that failed to parse -- renders as "-", the same
    "not measured" convention as format_bytes/format_rate, never as an empty
    column and never as the word "never" (Talk2M not reporting a date is not
    the same claim as "this device has never been seen").

    Talk2M's dateTime.iso8601 values carry no UTC offset; the decompiled
    encoder (XmlRpcDateUtils, see src/) always formats in UTC, so a naive
    (offset-less) value here is treated as UTC rather than local time.

    Shared by the CLI's `last seen` column and the fleet window's, which are
    both fixed-width table columns and so want the same compact form. The web
    UI deliberately words the same value as a sentence ("3 minutes ago")
    because it has the room; see the module docstring on wording versus value.
    """
    if not value:
        return DASH
    try:
        seen = datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return DASH
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=datetime.timezone.utc)
    reference = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=datetime.timezone.utc)
    elapsed = max(0.0, (reference - seen).total_seconds())
    if elapsed < 60:
        return "%ds" % elapsed
    minutes = elapsed / 60
    if minutes < 60:
        return "%dm" % minutes
    hours = minutes / 60
    if hours < 24:
        return "%dh" % hours
    return "%dd" % (hours / 24)


def format_lan(row):
    """The machine LAN as one short field: network address, prefix length.

    Not `lanIp/subnetMask`, which the CLI printed until `last seen` was added
    after it and exposed the consequence: a dotted mask makes the field 27
    characters against a column 18 wide, so every column to its right came
    out ragged. Two other reasons to prefer this form. It is the same thing
    the GUI's fleet list shows, and the two disagreeing about a column they
    both label "lan" is a small trap of its own. And it is the network that
    actually gets routed -- `ip route add <this> via <vpn ip>` -- rather than
    the Ewon's own address within it, which the expanded detail still shows.

    Falls back to whatever it was handed if that does not parse: a display
    helper has no business raising on odd data from a remote fleet.
    """
    lan_ip, mask = row.get("lanIp"), row.get("subnetMask")
    if not lan_ip:
        return DASH
    if not mask:
        return lan_ip
    try:
        return str(ipaddress.IPv4Network("%s/%s" % (lan_ip, mask), strict=False))
    except ValueError:
        return "%s/%s" % (lan_ip, mask)


def format_firmware(row):
    """`firmware`/`firmwareStatus` -> one short field: version, security flag folded in.

    "which of my sites need a security update" is the actual question this data
    answers (see backend._fetch_firmware), so that fact has to be visible in a
    fixed-width table without a column of its own -- a `!` prefix does that: it
    lands in the same character position on every row (this column is
    left-aligned), so scanning straight down catches it the way scanning the
    `status` column already catches "offline" without reading the whole word.
    A prefix rather than a suffix on purpose, for that same reason: a suffix's
    position drifts with the length of the version string above and below it.

    `None` (genuinely unknown -- see backend._unknown_firmware_status) renders
    as "-", the same "not measured" convention as format_bytes/format_last_seen.
    Uses .get() throughout: a row from a daemon whose fleet_rows() predates
    these two keys entirely must still render, not KeyError.

    This is the TERMINAL's answer. A window with a real toolkit has an icon and
    a colour to spend on the same fact and does not need a punctuation mark
    doing the job -- see `desktop/fleet.py`'s firmware column, which reads the
    same `security_flag()` this does and renders it natively instead.
    """
    version = row.get("firmware") or DASH
    return ("!" + version) if security_flag(row) else version


def security_flag(row):
    """Whether Talk2M says this device has a security update waiting.

    Strictly the flag and nothing derived from it: `firmwareStatus` is null in
    all three of its fields when nothing is known (backend._unknown_firmware_
    status), and the whole key is absent from a daemon that predates it -- and
    neither of those is "no update needed", which is why only an explicit true
    ever raises the marker.
    """
    status = (row or {}).get("firmwareStatus") or {}
    return status.get("securityUpgradeAvailable") is True


def holders_of(row):
    """`connectedUsers` -> a list of {"id", "name", "isMe"}. Never None.

    Talk2M's own answer is already that shape (backend.py's `_holder`), but a
    daemon whose `fleet_rows()` predates it sends bare user ids -- so an
    element that is not a dict is read as an id nobody has resolved a name
    for, which is exactly what it is. `name` stays None when Talk2M could not
    name the holder; it is never filled in with a guess.

    The same normalisation app.js's `holdersOf` does, in Python, so the two
    front ends cannot end up disagreeing about who is on a device.
    """
    raw = (row or {}).get("connectedUsers") or []
    holders = []
    for entry in raw:
        if isinstance(entry, dict):
            holders.append({"id": entry.get("id"),
                            "name": entry.get("name") or None,
                            "isMe": bool(entry.get("isMe"))})
        else:
            holders.append({"id": entry, "name": None, "isMe": False})
    return holders


def headline_holder(row):
    """Which of several holders a summary names: ours if we are one, else the first.

    `isMe` wins even when it is not first, because "you already have this open
    somewhere else" is the more actionable fact than naming whoever else also
    shows up connected. `connectDevice` is exclusive per Talk2M user, so more
    than one holder at a time is the unusual case anyway.

    None when nobody holds the device.
    """
    holders = holders_of(row)
    if not holders:
        return None
    for holder in holders:
        if holder["isMe"]:
            return holder
    return holders[0]


def format_holders(row):
    """The CLI's `held by` column: free / ours / someone else's.

    "-" when nobody has the device open, or when the row predates the key
    entirely (a stale daemon's fleet_rows(), same tolerance format_firmware
    and format_last_seen already have). "you" when this session's own user is
    one of the holders -- decided by the holder's own `isMe`, which backend.py
    already decided by comparing ids, never by comparing names, so this
    function does not need to and must not repeat that comparison itself.
    Otherwise the first holder's name, or "user <id>" when Talk2M's own
    UserInfo could not be resolved for it (see backend._fetch_users) -- never
    a blank, and never a guessed name. A second (or third...) holder is
    folded into a trailing "+N" rather than listed out: this is a summary for
    a fixed-width table, not a full accounting (`dump` is that).

    "you" is the CLI's wording for `isMe` and it is deliberately not shared:
    the fleet window says "your other session", which is the same fact spelled
    out for a surface with room for it. See the module docstring.
    """
    holders = holders_of(row)
    if not holders:
        return DASH
    headline = headline_holder(row)
    label = "you" if headline["isMe"] else (headline["name"] or "user %s" % headline["id"])
    extra = len(holders) - 1
    return label if extra <= 0 else "%s +%d" % (label, extra)

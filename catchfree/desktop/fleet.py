"""What the fleet window shows, decided without Qt.

Standard library only, and no PyQt6 anywhere in it -- the same rule `menu.py`
follows, for the same reason. Which columns exist, what a cell says, what the
search box matches, which rows a filter chip keeps, how a column sorts, whether
a device can be connected to at all and what to say when it cannot: every one
of those is a decision, and decisions in this project belong somewhere they can
be tested without a toolkit, a display or an account. `model.py` turns what is
here into a QAbstractTableModel and `window.py` into widgets; neither of them
decides anything.

It covers the whole window, not only the table -- the connection card's
five-step checklist is decided here too (`step_progress`, `STEP_LABELS`),
because it is the same kind of thing: a rule about what the data means, with no
toolkit in it.

NOTHING HERE IS NEW. Every rule below was settled once already, in
`web/assets/app.js` or in `cli.py`, and is written here in Python so the two
front ends cannot drift apart -- which the spec names as the standing risk of
having two. Where the shared VALUE lives in `catchfree/display.py`, this module
imports it rather than restating it; where only the WORDING differs, the
difference is deliberate and the docstring says so. In particular:

  * `isMe` means "your OTHER session" -- this account's own Talk2M user,
    connected from somewhere that is not this window. It does not mean
    "someone else", and it does not mean "not really held": connecting anyway
    still drops that session. app.js's holderName() says the same thing, and
    that wording is carried over here rather than reinvented.
  * A holder Talk2M could not name keeps its id ("user 93841"). Never a blank,
    never a guess.
  * A null renders as a dash, never as 0 and never as an empty cell.
  * Only an explicit `securityUpgradeAvailable: True` raises the security
    marker. `None` means "we do not know", which is not the same claim as "no".
  * A route conflict is a LIVE tunnel with one subnet routed by host instead.
    Amber, not green, and never red.
"""

import ipaddress

from ..display import (DASH, format_bytes, format_lan, format_last_seen,
                       format_rate, headline_holder, holders_of, security_flag)
from ..session import State

# -- the table ------------------------------------------------------------
#
# THE COLUMN SET, and why each one is here. A real fleet is ~280 sites and the
# question being asked at the table is nearly always "find the site, decide
# whether I can get into it": everything below earns its width against that,
# and everything left out failed it.
#
#   status       first, because it decides whether the row is actionable at
#                all. A word, not only a colour -- three of the six values are
#                visually close on purpose in the web UI, and colour alone is
#                never a status here either (the same reason app.js builds
#                rowLabel()). Sorting it groups the fleet by reachability,
#                which is a real thing to want.
#   name         what a person searches by, and what they call the site.
#   serial       required, and rightly: it is the number written on the box,
#                the one a customer reads out over the phone, and the only
#                field that identifies a device when two sites share a name.
#   description  the site label. Prose, so it is the column that gives way
#                first when the window is narrow.
#   lan          the network that actually gets routed (`ip route add <this>`),
#                as network/prefix -- format_lan, so this column and `catchfree
#                list`'s column of the same name can never disagree.
#   last seen    qualifies status: "offline, seen 3 minutes ago" and "offline,
#                seen 6 days ago" are different problems.
#   in use by    who would be disconnected if you connected here. connectDevice
#                is exclusive per Talk2M user, so this is a consequence, not a
#                decoration.
#   firmware     the version, and whether a security update is waiting. The
#                second half is the part anyone scans for.
#
# LEFT OUT, deliberately:
#   id           a Talk2M integer nobody at a site can read. It is the model's
#                identity -- carried on every cell as ID_ROLE -- not a column.
#   vpnIp        null for 279 rows out of 280 (Talk2M fills it in only for
#                devices with a tunnel), so a column of dashes that buries the
#                one row where it says something. It is on the connection card
#                instead, where it is always about the tunnel in hand.
#   subnetMask   folded into `lan` as a prefix length; the dotted form makes
#                the column 27 characters wide to say the same thing.
#   statusText   HMS's own firmware wording, which is a sentence. It is the
#                firmware cell's tooltip, not a column.

COL_STATUS = 0
COL_NAME = 1
COL_SERIAL = 2
COL_DESCRIPTION = 3
COL_LAN = 4
COL_LAST_SEEN = 5
COL_HOLDER = 6
COL_FIRMWARE = 7

COLUMNS = ("Status", "Name", "Serial", "Description", "LAN",
           "Last seen", "In use by", "Firmware")

# Which columns are prose and may be squeezed when the window is narrow, and
# which are values that are either complete or misleading. Same split cli.py's
# `elastic` argument draws for the same data.
ELASTIC_COLUMNS = (COL_NAME, COL_DESCRIPTION, COL_HOLDER)

# backend.STATUS_NAMES, in the words a person (or a screen reader) would say
# rather than the wire enum -- app.js's STATUS_WORDS, carried over. Only ever
# used for display: `connect_blocked` and the filters all still compare the raw
# six values, so a wording change here can never change what a row does.
STATUS_WORDS = {
    "online": "online",
    "offline": "offline",
    "disabled": "disabled",
    "waking": "waking up",
    "approval": "awaiting approval",
    "unknown": "unknown",
}

# The order the status column sorts in: most reachable first. Alphabetical
# would interleave "disabled" and "offline" among the useful ones and would
# put "approval" at the top, which is nobody's idea of a sorted fleet.
STATUS_RANK = {"online": 0, "waking": 1, "approval": 2,
               "unknown": 3, "offline": 4, "disabled": 5}


def status_word(status):
    """One of the six wire values as a word. Unknown values pass through."""
    return STATUS_WORDS.get(status, status or "unknown")


def connect_blocked(status):
    """Whether connecting to a device in this state would fail at Talk2M.

    Talk2M has to reach the Ewon before a tunnel can open; an offline or
    disabled device fails that every time. Refusing here says so before the
    round trip, not after. "waking" and "approval" are mid-transition, not
    unreachable, and "unknown" is "we were not told", not "no" -- none of the
    three is a claim this function can honestly make, so none of them blocks.
    """
    return status in ("offline", "disabled")


def connect_reason(row):
    """Why a device cannot be connected to, in a sentence. "" when it can be.

    Shown on the disabled action, so the refusal is never silent: a greyed-out
    button with no explanation is the single most annoying thing a fleet list
    can do.
    """
    name = (row or {}).get("name") or "This device"
    status = (row or {}).get("status")
    if status == "offline":
        return "%s is offline. Connecting would fail at Talk2M after a round trip." % name
    if status == "disabled":
        return "%s is disabled in Talk2M and cannot be reached." % name
    return ""


# -- who is holding a device ----------------------------------------------

def holder_name(holder):
    """One holder, in the words this window shows.

    "your other session" is `isMe`, and isMe alone -- decided in backend.py by
    comparing Talk2M user ids, never names, so this must not second-guess it.
    It means this account's own user is connected from somewhere that is not
    this window (eCatcher on another machine, the CLI, a browser), and
    connecting here would knock that session off just as surely as a
    colleague's.

    Spelled out rather than the CLI's "you" because this column has the room
    and "you" next to a device this window is not connected to reads as a
    contradiction. Same wording as app.js's holderName(), which is the front
    end this one is replacing for that person.

    An unresolved holder (name None -- User.getInfos is role-gated, see
    backend._fetch_users) keeps its id and says so: never a blank, never an
    invented name.
    """
    if holder.get("isMe"):
        return "your other session"
    if holder.get("name"):
        return holder["name"]
    identifier = holder.get("id")
    if identifier is None or identifier == "":
        return "another Talk2M user"
    return "user %s" % identifier


def holder_label(row, connected_id=None):
    """The one holder the row names, plus "+N" for any others. None when free.

    Ours wins the headline even when it is not first (headline_holder decides
    that, shared with the CLI): "you already have this open elsewhere" is the
    more actionable fact.

    `connected_id` is the device THIS window holds a tunnel to, and it exists
    because of a lie it would otherwise tell. Once a fleet is refreshed while
    connected, Talk2M reports this session's own user as a holder of the device
    it is connected to (backend.fleet_rows does, and DirectBackend._refresh_
    connections exists to make that happen promptly) -- so `isMe` is true, and
    "your other session" would be exactly wrong about the one device that is
    NOT another session. It says so plainly instead. app.js reaches the same
    place from the other side, by excluding the connected row from its "in use"
    chip entirely; naming it is strictly more informative and contradicts
    nothing.
    """
    if connected_id is not None and str(row.get("id")) == str(connected_id):
        return "this session"
    headline = headline_holder(row)
    if headline is None:
        return None
    extra = len(holders_of(row)) - 1
    label = holder_name(headline)
    return label if extra <= 0 else "%s +%d" % (label, extra)


def holder_note(row, connected_id=None):
    """The sentence shown before connecting to a device someone already has.

    Two cases, because they are two different consequences: knocking a
    colleague off their session, or knocking yourself off your own. Neither is
    a failure -- this is amber, never red.

    "" for the device this window is already connected to: there is nothing to
    warn about, and warning that connecting would disconnect the connection you
    are looking at reads as a bug.
    """
    if connected_id is not None and str(row.get("id")) == str(connected_id):
        return ""
    headline = headline_holder(row)
    if headline is None:
        return ""
    if headline.get("isMe"):
        return ("Your own Talk2M user is connected to this device in another "
                "session right now. Connecting here will disconnect it.")
    return ("%s is connected to this device right now. Connecting here will "
            "disconnect them." % holder_name(headline))


def firmware_note(row):
    """HMS's own wording about this firmware, for the cell's tooltip. "" if none.

    `statusText` verbatim, never a sentence composed here -- see
    backend._fetch_firmware. The security flag is rendered as a marker on the
    cell itself (that is what anyone scans for); this is the detail behind it.
    """
    status = (row or {}).get("firmwareStatus") or {}
    return status.get("statusText") or ""


# -- search and the filter chips ------------------------------------------

# The four chips, in the order they appear. "Offline" is deliberately
# connect_blocked(): the chip promises "cannot be reached now", and that is
# already the exact rule the Connect action refuses on -- offline (Talk2M
# cannot see it) and disabled (Talk2M turned it off) both fail every connect
# attempt, so both belong here. Nothing is ever invisible: All always includes
# every row.
FILTER_ALL = "all"
FILTER_ONLINE = "online"
FILTER_OFFLINE = "offline"
FILTER_CONNECTED = "connected"
FILTERS = ((FILTER_ALL, "All"),
           (FILTER_ONLINE, "Online"),
           (FILTER_OFFLINE, "Offline"),
           (FILTER_CONNECTED, "Connected"))


def search_text(row):
    """Everything the search box looks in, as one lowercased string.

    Name, description, serial, LAN and whoever is holding the device -- the
    fields a person scanning 280 customer sites would type a fragment of, and
    every one of them is a field the row actually SHOWS. That is the rule this
    list follows, and it is app.js's: what is on screen can be searched for.

    Both forms of the LAN are in here: `lanIp` (192.168.77.1, the Ewon's own
    address, which is what someone has written down) and the network the LAN
    column displays (192.168.77.0/24). Typing either finds the row.

    vpnIp and status are deliberately excluded. vpnIp is empty for 279 rows out
    of 280, and status has its own column and its own chip -- typing "online"
    into a search box that also has an Online chip beside it is not a feature,
    it is two ways to do one thing that disagree at the edges.

    Precomputed once per row by the model rather than rebuilt per keystroke;
    see model.py, and the reason is measurable -- 280 rows times a keystroke is
    the one place in this window where an allocation per row per event shows up.
    """
    parts = [row.get("name"), row.get("description"), row.get("sn"),
             row.get("lanIp"), format_lan(row), holder_label(row)]
    return " ".join(str(part) for part in parts if part).lower()


def matches(row, needle, haystack=None):
    """Whether one row survives the search box. An empty search keeps everything.

    `haystack` lets a caller hand in a precomputed search_text(); without it
    this recomputes, so the function is usable on its own in a test.
    """
    if not needle:
        return True
    if haystack is None:
        haystack = search_text(row)
    return needle in haystack


def connected_device_id(snapshot):
    """The device id of the tunnel THIS session holds, or None.

    The only correct source of "which row is the connected one" -- never a
    row's own vpnIp, which Talk2M fills in for devices there is no tunnel to at
    all (keying off it painted most of a real fleet green once, in a client
    whose whole job is to hold exactly one tunnel), and never status.device
    without checking state, which stays populated for a beat after a connect
    has already unwound.
    """
    snapshot = snapshot or {}
    if snapshot.get("state") != State.CONNECTED:
        return None
    device = (snapshot.get("status") or {}).get("device") or {}
    return device.get("id")


def is_held_row(row, connected_id=None):
    """The Connected chip's membership test.

    The device THIS session holds, union whatever DeviceConnectionInfo's
    connectedUserIds says is held by anyone at all. Never invented.
    """
    if connected_id is not None and str(row.get("id")) == str(connected_id):
        return True
    return bool(row.get("connectedUsers"))


def chip_matches(row, mode, connected_id=None):
    """Whether one row survives a filter chip. Combines with the search, never
    replaces it -- both apply, which is app.js's rule and the only one that
    does not surprise anyone."""
    if mode == FILTER_ONLINE:
        return row.get("status") == "online"
    if mode == FILTER_OFFLINE:
        return connect_blocked(row.get("status"))
    if mode == FILTER_CONNECTED:
        return is_held_row(row, connected_id)
    return True


# -- what each cell says ---------------------------------------------------

def cell_text(row, column, connected_id=None):
    """The text of one cell. A null is a dash -- never 0, never blank.

    A blank cell reads as "nothing to say about this row" only if every other
    row is blank too; among 279 filled ones it reads as a rendering bug. The
    dash is the same convention `catchfree list` and the web UI both use.

    `connected_id` only reaches the `In use by` column -- see holder_label. It
    is deliberately NOT threaded into search_text() or sort_key(): those two
    are precomputed once per fleet, and recomputing 280 haystacks every time a
    tunnel comes up or goes down would be churn for the sake of one row.
    Searching for the words "this session" therefore does not find it; the row
    is already bold and already under the Connected chip.
    """
    if column == COL_STATUS:
        return status_word(row.get("status"))
    if column == COL_NAME:
        return row.get("name") or DASH
    if column == COL_SERIAL:
        return row.get("sn") or DASH
    if column == COL_DESCRIPTION:
        return row.get("description") or DASH
    if column == COL_LAN:
        return format_lan(row)
    if column == COL_LAST_SEEN:
        return format_last_seen(row.get("lastSeen"))
    if column == COL_HOLDER:
        return holder_label(row, connected_id) or DASH
    if column == COL_FIRMWARE:
        return row.get("firmware") or DASH
    return ""


def row_tooltip(row, connected_id=None):
    """The whole row as one hover string: every column, plus what is not a column.

    Qt announces a table cell to a screen reader with its own header already,
    so unlike the web UI's rowLabel() this is not carrying the accessible name
    -- the native table does that. It carries the two things the columns cannot:
    HMS's own firmware wording, and the consequence of connecting here.
    """
    lines = ["%s   %s" % (row.get("name") or DASH, status_word(row.get("status")))]
    for column in (COL_SERIAL, COL_DESCRIPTION, COL_LAN, COL_LAST_SEEN):
        lines.append("%s: %s" % (COLUMNS[column], cell_text(row, column)))
    firmware = row.get("firmware") or DASH
    said = firmware_note(row)
    lines.append("Firmware: %s" % (("%s - %s" % (firmware, said)) if said else firmware))
    note = holder_note(row, connected_id)
    if note:
        lines.append(note)
    reason = connect_reason(row)
    if reason:
        lines.append(reason)
    return "\n".join(lines)


def sort_key(row, column):
    """The value one column sorts on. Never the displayed text.

    Sorting the DISPLAYED text would sort "45s" before "6d" before "3m", which
    is alphabetical and meaningless -- the whole reason a table model separates
    display from sort. Every key below is a tuple whose first element is a
    "known / not known" flag, so an absent value lands at one end of the sort
    rather than in the middle of it, and the direction of that is the sort
    indicator's to decide.

    Three of them are worth naming:

      status     ranked by reachability (STATUS_RANK), not alphabetically.
      last seen  the raw ISO-8601 string. One account's rows all come from one
                 formatter (backend._last_seen), so a string comparison orders
                 them correctly without parsing 280 dates on every click.
      firmware   security-flagged rows first, then the version. "Sort by
                 firmware" is asked in order to answer "what needs attention",
                 so that is what it answers.
    """
    if column == COL_STATUS:
        return (STATUS_RANK.get(row.get("status"), len(STATUS_RANK)),
                status_word(row.get("status")))
    if column == COL_LAST_SEEN:
        last_seen = row.get("lastSeen")
        return (1, last_seen) if last_seen else (0, "")
    if column == COL_HOLDER:
        label = holder_label(row)
        return (1, label.lower()) if label else (0, "")
    if column == COL_FIRMWARE:
        # False sorts before True, so ascending puts the flagged rows first.
        return (not security_flag(row), (row.get("firmware") or "").lower())
    if column == COL_LAN:
        # Sorted as text, not as an address: format_lan already falls back to
        # whatever it was handed for anything that will not parse, and a fleet
        # whose LANs are all 192.168.x.0/24 orders identically either way.
        return (1, format_lan(row))
    text = cell_text(row, column)
    return (0, "") if text == DASH else (1, text.lower())


# -- the connection card ---------------------------------------------------

# The ORDER and MEMBERSHIP of the checklist come from Bridge.steps(), i.e.
# session.STEPS. This is only the wording, and a step it has no word for
# renders under its own id rather than disappearing -- so a step added in
# Python shows up here the day it is added, unnamed but never missing. Same
# contract, and the same five labels, as app.js's STEP_LABELS.
STEP_LABELS = {
    "endpoint": "Endpoint chosen",
    "tunnel": "Tunnel up",
    "registered": "Talk2M sees the tunnel",
    "device": "Device connected",
    "route": "LAN routed",
}

STEP_PENDING = "pending"
STEP_ACTIVE = "active"
STEP_DONE = "done"
STEP_FAILED = "failed"

# What each state reads as. The marker beside a step is a glyph and a colour,
# and neither is a word -- this is, and it is what goes in the accessible name.
STEP_WORDS = {STEP_DONE: "done", STEP_ACTIVE: "in progress",
              STEP_FAILED: "failed", STEP_PENDING: "pending"}

# The marker beside each step. Shapes first, colour second: the same reason
# icon.py gives four tray states four shapes rather than four colours, and the
# same three marks cli.py's STEP_GLYPH already prints for the same events. A
# pending step gets a hollow ring of its own so the list has five visible rows
# from the moment it appears, rather than growing as it goes -- a checklist
# that tells you up front how many steps there are is the point of it.
STEP_GLYPHS = {STEP_PENDING: "○",   # ○  not started
               STEP_ACTIVE: "◌",    # ◌  running, same glyph as cli's "start"
               STEP_DONE: "✓",      # ✓
               STEP_FAILED: "✗"}    # ✗

# Which backend kinds are a real Talk2M session. Anything else is canned data
# and has to say so, permanently and uncloseably: a window showing five made-up
# devices must never be mistakable for a fleet. Same list, and the same
# sentence, as app.js's REAL_BACKEND_KINDS/FAKE_DATA_LABEL.
REAL_BACKEND_KINDS = ("DirectBackend", "ServiceBackend")
FAKE_DATA_LABEL = "Fake data · not a real Talk2M session"


def is_real_data(snapshot):
    return (snapshot or {}).get("backendKind") in REAL_BACKEND_KINDS


def step_label(step):
    return STEP_LABELS.get(step, step)


def attempt_events(events, steps):
    """The events belonging to the attempt in progress, or the one that failed.

    `events` is a rolling buffer several attempts deep, so the slice starts at
    the last time the FIRST step said "start". Derived from the buffer every
    time rather than accumulated as events arrive, so it is the same answer
    whether they came in live or were replayed by logs() into a window that
    opened halfway through a connect.
    """
    if not steps:
        return []
    first = steps[0]
    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        if event.get("step") == first and event.get("status") == "start":
            return list(events[index:])
    return []


def step_progress(events, steps):
    """-> {step: (state, message)} for the attempt in progress.

    "log" is openvpn's own stdout and belongs in a log pane, not in the
    checklist; so is any step Bridge.steps() does not name.
    """
    progress = {}
    for event in attempt_events(events, steps):
        step = event.get("step")
        if step == "log" or step not in steps:
            continue
        status = event.get("status")
        state = STEP_DONE if status == "ok" else (
            STEP_FAILED if status == "fail" else STEP_ACTIVE)
        progress[step] = (state, event.get("message") or "")
    return progress


def step_count(progress, steps):
    """"2 / 5" -- how far in. None when the attempt has left no trace at all.

    A count and not a progress bar: the five steps take wildly different times
    (choosing an endpoint is instant, waiting for Talk2M to see the tunnel is
    not), so a bar would be a lie told smoothly.
    """
    seen = sum(1 for step in steps if step in progress)
    done = sum(1 for step in steps if progress.get(step, (None,))[0] == STEP_DONE)
    return "%d / %d" % (done, len(steps)) if seen else None


def route_message(events, steps):
    """The route step's own words for what it did about a conflict. "" if none.

    The wording is the backend's, never ours: vpn.plan_routes made the decision
    and session.py wrote the sentence, and a second sentence composed here
    would be a second source of truth for it.
    """
    for event in reversed(attempt_events(events, steps)):
        if event.get("step") == "route" and event.get("status") == "ok":
            return event.get("message") or ""
    return ""


def statistics_rows(stats):
    """The live readout, as (label, value) pairs. Always the same rows.

    Rates first, because "is anything moving right now" is the question a live
    connection prompts; totals and latency after it. Every value goes through
    format_bytes/format_rate, so a reading nobody could take is a dash and
    never a zero -- and the first sample after a connect legitimately has
    totals but no rate yet (see stats.py), which is exactly that case.
    """
    stats = stats or {}
    rtt = stats.get("rtt")
    loss = stats.get("loss")
    return (
        ("Throughput", "in %s   out %s" % (format_rate(stats.get("rxRate")),
                                           format_rate(stats.get("txRate")))),
        ("Traffic", "%s in / %s out" % (format_bytes(stats.get("rxBytes")),
                                        format_bytes(stats.get("txBytes")))),
        ("Latency", DASH if rtt is None else "%.1f ms" % rtt),
        ("Packet loss", DASH if loss is None else "%.0f%%" % loss),
    )


# The Gateway row's label, named once because two things need to agree on it:
# connection_rows() below, which produces the row, and connection_links(),
# which says that row is a link. A string literal in both is a drift waiting
# to happen -- a link keyed to a label nothing renders is silent.
GATEWAY_LABEL = "Gateway"


def gateway_url(status):
    """`http://<the Ewon's VPN address>`, or None when there is nothing to open.

    An Ewon serves its own web interface on the address Talk2M hands back from
    connectDevice -- `status["gateway"]`, the very value the Gateway row shows.
    Port 80 is implicit, which is eCatcher's own default: see
    `ActiveConnectionTreeModel.rootHttpPort = 80`, which only reads the device's
    real HTTP port when firewall filtering is level 3 or higher. Reading that
    would cost an API call this client deliberately does not make, and the
    consequence -- a link to a port nothing answers on -- is a browser error
    page, never a wrong action.

    None for everything that is not a bare IPv4 literal: an idle session, a
    missing field, a hostname, an IPv6 address, `javascript:...`, anything with
    a space in it, anything that is not a string at all. That is not
    defensiveness for its own sake. This answer is handed to a browser, and in
    the Qt window it is also the one string in that card allowed near the
    rich-text engine (see window.py's `_Facts`). "No link" is a correct,
    complete outcome for every one of those inputs, so it is the default.

    The same rule exists a second time, in `web/assets/app.js`'s `gatewayUrl`,
    for the browser front end -- which cannot import this. The two are kept
    honest by testing the same cases on both sides, including the leading-zero
    one that `ipaddress` rejects and a naive regex would not.
    """
    gateway = (status or {}).get("gateway")
    # bool is an int, and neither is an address. isinstance first, so a
    # non-string never reaches IPv4Address at all.
    if not isinstance(gateway, str):
        return None
    try:
        ipaddress.IPv4Address(gateway)
    except ValueError:
        # AddressValueError, which is a ValueError. Surrounding whitespace,
        # a leading zero, a prefix length and five octets all land here.
        return None
    return "http://%s" % gateway


def connection_links(status):
    """Which of connection_rows()' labels are links, and to what.

    A dict rather than a fourth element on each row: the rows are (label,
    value) pairs that three call sites and a pile of tests already read that
    way, and all but one row will never be a link. Empty for most sessions,
    which is the shape `_Facts.set_pairs` expects.
    """
    url = gateway_url(status)
    return {GATEWAY_LABEL: url} if url else {}


def connection_rows(status):
    """The facts about the tunnel in hand, as (label, value) pairs.

    `Overlaps` and `Route mode` only appear when there IS a conflict: a field
    reading "-" on every ordinary connection buries the one time it says
    something. routeMode is shown as the backend's own word ("hosts",
    "subnet", "none") rather than translated -- it is a field, and fields read
    as data.
    """
    status = status or {}
    rows = [(GATEWAY_LABEL, status.get("gateway") or DASH),
            ("Interface", status.get("ifname") or DASH),
            ("VPN address", status.get("vpnIp") or DASH),
            ("Routes", ", ".join(status.get("routes") or []) or DASH)]
    if status.get("conflict"):
        rows.append(("Overlaps", status["conflict"]))
        rows.append(("Route mode", status.get("routeMode") or DASH))
    return tuple(rows)


# -- recent devices, persisted --------------------------------------------

# How many devices this front end remembers connecting to. Short: it feeds a
# panel menu, and a menu long enough to scroll is worse than no menu -- 280
# sites belong in the window, which is now where they are.
RECENT_MEMORY = 10


def recent_ids(setting, limit=RECENT_MEMORY):
    """bridge settings' "recentDevices" string -> a list of ids, most recent first.

    Never raises and never rejects the whole value for one bad element: this
    reads a file a person could have edited, and losing a recent list is not
    worth an exception on the path that draws the window. Blanks are dropped,
    duplicates collapse to their first appearance, and the result is capped --
    a hand-edited file with a thousand entries must not turn into a thousand
    menu actions.
    """
    if not isinstance(setting, str):
        return []
    seen = []
    for part in setting.split(","):
        key = part.strip()
        if key and key not in seen:
            seen.append(key)
        if len(seen) >= limit:
            break
    return seen


def recent_setting(ids, limit=RECENT_MEMORY):
    """A list of ids -> the string that goes back into the settings file.

    An id containing a comma would corrupt the encoding on the way back in, so
    it is dropped rather than escaped: Talk2M device ids are integers, this can
    only fire for a value that was never a device id, and a codec with an
    escape rule is a codec with a bug in its escape rule.
    """
    out = []
    for identifier in ids or ():
        key = str(identifier).strip()
        if key and "," not in key and key not in out:
            out.append(key)
        if len(out) >= limit:
            break
    return ",".join(out)

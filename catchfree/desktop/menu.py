"""What the tray's menu says, decided without Qt.

Standard library only, and no PyQt6 anywhere in it: every rule here -- which
of the four states an icon should show, what the headline reads, whether
Disconnect belongs in the menu at all, which devices are worth one click --
is a decision, and decisions in this project belong somewhere they can be
tested without a toolkit, a display or an account. `tray.py` turns what this
file returns into QActions and nothing more.

It is also where the drift the spec warns about gets caught: the same rules
the web UI already settled (a null renders as a dash; "connecting" covers
disconnecting too; a failure is only a failure once the session is back in
idle) are written once here, so the window that lands next reads them out of
the same place rather than reinventing them a third time.
"""

import time

# From catchfree.display, which is where these live now. They used to be
# imported from cli.py -- a front end reaching into the command line, which is
# the dependency arrow pointing backwards -- and the comment that stood here
# said stats.py was where they should go once a third caller wanted them. The
# fleet window is that third caller, and by then it wanted six of them, not
# two, most of which have nothing to do with interface counters. See
# display.py's own docstring for the split it draws.
from ..display import format_bytes, format_rate
from ..session import State

# The five the icon can draw, and the only values tray_state() returns.
# Deliberately not session.State: "failed" is not a state the state machine
# has -- it is idle plus the memory of how it got there -- and "disconnecting"
# is not worth a sixth icon when it looks exactly like connecting to a person
# glancing at a panel.
#
# DEGRADED is a LIVE tunnel whose LAN collided with a network this machine is
# already on, so one subnet went to host routes instead (status.conflict, see
# vpn.plan_routes). It is amber, not green, and that was wrong here until the
# fleet window landed: the tray reported a conflicted tunnel as plain
# "connected", which is a claim that everything routed as asked -- and the one
# person who needs to know otherwise is exactly the person staring at the panel
# wondering why only one address answers. The web UI has drawn this amber since
# it was written (style.css's `body[data-card="conflict"] { --state: var(--warn) }`);
# this is the tray catching up to it, not a new decision.
CONNECTED = "connected"
CONNECTING = "connecting"
DEGRADED = "degraded"
IDLE = "idle"
FAILED = "failed"
TRAY_STATES = (CONNECTED, CONNECTING, DEGRADED, IDLE, FAILED)

# The states that mean "there is a tunnel up right now". Both of them: a
# conflict is a working tunnel with one subnet routed differently, not a
# failure, so anything asking "am I connected" must say yes for both.
LIVE_STATES = (CONNECTED, DEGRADED)

# How many devices the "recent" section offers. Short on purpose: this is a
# panel menu, not the fleet list -- 280 sites belong in the window (or in
# `catchfree list`), and a menu long enough to need scrolling is worse than no
# menu at all.
RECENT_LIMIT = 5

# What a missing reading renders as, matching cli.py's format_bytes() and the
# web UI's own DASH. Never "0": a counter nobody could read is not zero.
DASH = "-"


def tray_state(snapshot, last_fail=None, pending=False):
    """-> one of TRAY_STATES, from everything the tray currently knows.

    `snapshot` is Bridge.snapshot() (or None before the first one has come
    back). `last_fail` is the last event with status "fail" since the last
    attempt began, or None. `pending` is True between the moment a connect is
    submitted and the moment anything at all comes back -- without it the icon
    would sit on "idle" for the whole round trip to the daemon, which is the
    one moment someone is actually watching it.

    The precedence mirrors app.js's cardKind(): the state machine's own word
    wins while it is still moving, "failed" is only reachable from idle --
    while a failed attempt is still unwinding, "disconnecting" is the truer
    description of where things are -- and a connected session with a route
    conflict is DEGRADED rather than CONNECTED, which is the same distinction
    app.js draws between its "connected" and "conflict" cards.
    """
    state = (snapshot or {}).get("state") or State.IDLE
    if state in (State.CONNECTING, State.DISCONNECTING):
        return CONNECTING
    if state == State.CONNECTED:
        # The tunnel is up either way. `conflict` names the network that
        # overlapped; it is only ever set alongside routeMode "hosts", and only
        # by the backend that made the decision -- never inferred here.
        conflict = ((snapshot or {}).get("status") or {}).get("conflict")
        return DEGRADED if conflict else CONNECTED
    if pending:
        return CONNECTING
    return FAILED if last_fail else IDLE


def device_name(snapshot):
    """The device in the current status, or None. Never a guess."""
    device = ((snapshot or {}).get("status") or {}).get("device") or {}
    return device.get("name") or None


def can_disconnect(snapshot):
    """Whether there is anything to disconnect.

    The same test cmd_disconnect makes before it claims to have dropped
    something (`state != idle`), so the menu offers the action exactly when
    the CLI would report having done something. Disconnecting counts: the
    teardown is already running, and a second request is harmless
    (Backend.disconnect is idempotent) -- but the far more common reading of a
    menu with no Disconnect in it while a tunnel is visibly up is "this app has
    lost track of the tunnel".
    """
    return ((snapshot or {}).get("state") or State.IDLE) != State.IDLE


def uptime_text(since, now=None):
    """A tunnel's age as h:mm:ss (or m:ss under an hour). DASH when unknown.

    RECOMPUTED from `since` on every call, never incremented -- the same rule
    app.js's uptimeText() is built on, and for the same reason: a counter
    ticked by a timer reports how long this process has been awake rather than
    how old the tunnel is, which is exactly the wrong answer after a laptop
    has slept and someone is looking at the panel to find out whether the
    tunnel survived.
    """
    if since is None or since == "":
        return DASH
    try:
        seconds = int((now if now is not None else time.time()) - float(since))
    except (TypeError, ValueError):
        return DASH
    if seconds < 0:
        seconds = 0                      # a clock that stepped backwards
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return "%d:%02d:%02d" % (hours, minutes, secs)
    return "%d:%02d" % (minutes, secs)


def throughput_text(stats):
    """Rates as one short string, e.g. "in 12.0 KiB/s  out 1.2 KiB/s".

    Rates, not totals: a panel menu answers "is anything moving right now".
    Both render as DASH until there are two samples to difference -- see
    stats.py, where a first sample deliberately has totals but no rate.

    "in"/"out", not "down"/"up", and the reason is the line this sits on:
    `cmd_status --stats` already says "traffic  in ... out ...", and "up"
    directly after "up 0:04:12" would be the same word doing two jobs a
    centimetre apart.
    """
    stats = stats or {}
    return "in %s  out %s" % (format_rate(stats.get("rxRate")),
                              format_rate(stats.get("txRate")))


def traffic_text(stats):
    """Totals, for the second line: "12.3 MiB in / 4.5 MiB out"."""
    stats = stats or {}
    return "%s in / %s out" % (format_bytes(stats.get("rxBytes")),
                               format_bytes(stats.get("txBytes")))


def headline(snapshot, state, last_fail=None, now=None, pending_name=None):
    """-> (title, detail): the two disabled lines at the top of the menu.

    `detail` may be "" -- an idle tray has nothing to add to "Not connected"
    and a blank second line would just be a hole in the menu.

    `pending_name` is the device a click has just asked for, before anything
    has come back. Without it the first second of every connect reads
    "Connecting" with no name -- the snapshot still says idle, so there is
    nothing else to take a name from, and that is exactly the moment someone
    wants to see which site they picked.

    Everything here comes out of the snapshot the tray already holds; nothing
    in this function calls anything, which is what lets the menu refresh at
    1 Hz while it is open without a round trip to the daemon for each tick.
    """
    status = (snapshot or {}).get("status") or {}
    name = device_name(snapshot)
    if state in LIVE_STATES:
        title = name or "Connected"
        detail = "up %s   %s" % (uptime_text(status.get("since"), now),
                                 throughput_text((snapshot or {}).get("stats")))
        if status.get("conflict"):
            # A live tunnel with one subnet routed by host instead, because it
            # collided with a network this machine is already on. Worth saying
            # -- someone wondering why only one address answers deserves the
            # reason -- and the icon says so too: tray_state() returns DEGRADED
            # for exactly this, so the amber and this sentence always agree.
            detail = "%s   (%s routed by host)" % (detail, status["conflict"])
        return title, detail
    if state == CONNECTING:
        if (snapshot or {}).get("state") == State.DISCONNECTING:
            return ("Disconnecting %s" % name if name else "Disconnecting"), ""
        # pending_name only here: while connecting there is nothing else to
        # take a name from, but a CONNECTED status that somehow carries no
        # device must not be labelled with whatever was last clicked.
        target = name or pending_name
        return ("Connecting to %s" % target if target else "Connecting"), ""
    if state == FAILED:
        fail = last_fail or {}
        return "Connection failed", fail.get("message") or ""
    return "Not connected", ""


def _last_seen_key(row):
    """Sort key putting the most recently seen device first.

    lastSeen is an ISO-8601 string or None (see backend._last_seen), and one
    account's rows all come from one formatter, so a plain string comparison
    orders them correctly without parsing anything. None sorts last: "Talk2M
    never said" is not the same as "seen a long time ago", and guessing a date
    for it would put unknown devices in the middle of a list they have no
    business being in.
    """
    last_seen = row.get("lastSeen")
    return (0, "") if last_seen is None else (1, last_seen)


def recent_devices(fleet, recent_ids=(), limit=RECENT_LIMIT, exclude=None):
    """The short list of devices the menu offers to connect to.

    Two sources, in order:

      1. `recent_ids` -- what this tray has already connected to, most recent
         first. That is the list someone actually means by "recent".
      2. whatever online devices are left, most recently seen first, to fill
         up to `limit`.

    The second source exists because the first is empty on every fresh start:
    the tray remembers connections for its own lifetime only, and there is
    nowhere to persist them (bridge.py's SETTINGS_DEFAULTS is a closed schema
    -- deliberately, so a front end cannot quietly write a password into it --
    and adding a field is a decision for that file, not for this one). An
    empty "recent" section on first launch would make the tray look broken;
    the fleet's own most-recently-seen online devices are the honest
    stand-in, and they are exactly the ones worth one click anyway.

    `exclude` is the device already connected: offering to connect to it would
    fail (Backend.connect refuses while a tunnel is up) and reads as a bug.
    """
    by_id = {}
    for row in fleet or []:
        by_id[str(row.get("id"))] = row
    excluded = None if exclude is None else str(exclude)

    chosen = []
    seen = set()

    def take(row):
        key = str(row.get("id"))
        if key in seen or key == excluded:
            return
        seen.add(key)
        chosen.append(row)

    for device_id in recent_ids or ():
        row = by_id.get(str(device_id))
        if row is not None and len(chosen) < limit:
            take(row)
    if len(chosen) < limit:
        online = [row for row in (fleet or []) if row.get("status") == "online"]
        online.sort(key=lambda row: (row.get("name") or "").lower())
        online.sort(key=_last_seen_key, reverse=True)
        for row in online:
            if len(chosen) >= limit:
                break
            take(row)
    return chosen

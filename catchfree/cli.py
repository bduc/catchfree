"""The command line: argv in, backend calls, text out. No protocol, no openvpn."""

import argparse
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import time
import webbrowser
import xmlrpc.client

from .backend import DEVICE_LOG_LINES, DirectBackend, FakeBackend, log_message
# Re-exported, not merely used: these six were defined in this file until the
# fleet window became their third caller, and a GUI importing from the command
# line is the dependency arrow pointing backwards (see display.py's own
# docstring). They keep their `cli.format_*` names here so nothing that already
# reaches for them -- the tests included -- has to care that they moved.
from .display import (format_bytes, format_firmware, format_holders, format_lan,
                      format_last_seen, format_rate)
from .dump import json_default
from .errors import Talk2MError
from .protocol import ACCOUNT_SERVER
from .service import (DEFAULT_SOCKET, ServiceBackend, check_skew, describe_skew,
                     service_available, service_probe)
from .vpn import ECATCHER_TAP, IS_WINDOWS, is_admin

DEFAULT_CREDENTIALS = os.path.join(os.path.expanduser("~"), ".catchfree.json")

STEP_GLYPH = {"start": "◌", "ok": "✓", "fail": "✗"}


def load_credentials(path):
    """Read {"account","user","password"} from a JSON file.

    Keeps the password out of shell history, argv (visible to other processes
    via ps or Task Manager) and any terminal transcript. Restrict the file:
    chmod 600, or on Windows `icacls %USERPROFILE%\\.catchfree.json /inheritance:r
    /grant:r %USERNAME%:R`.
    """
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not IS_WINDOWS and (os.stat(path).st_mode & 0o077):
        print("warning: %s is readable by other users; chmod 600 it" % path, file=sys.stderr)
    return {key: data.get(key) for key in ("account", "user", "password")}


def resolve_credentials(args, stored):
    return tuple(getattr(args, field) or stored.get(field)
                 for field in ("account", "user", "password"))


def build_parser():
    parser = argparse.ArgumentParser(description="Talk2M VPN client (unofficial)")
    parser.add_argument("--credentials",
                        default=os.environ.get("CATCHFREE_CREDENTIALS", DEFAULT_CREDENTIALS),
                        help='JSON file with {"account","user","password"} (default %s)'
                             % DEFAULT_CREDENTIALS)
    parser.add_argument("--account", default=os.environ.get("CATCHFREE_ACCOUNT"))
    parser.add_argument("--user", default=os.environ.get("CATCHFREE_USER"))
    parser.add_argument("--password", default=os.environ.get("CATCHFREE_PASSWORD"))
    parser.add_argument("--sms-code", help="2FA code, if the account enforces two-step login")
    parser.add_argument("--send-sms", action="store_true",
                        help="ask Talk2M to text a 2FA code to the primary phone")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--server", default=os.environ.get("CATCHFREE_SERVER"),
                        help="account server (default %s)" % ACCOUNT_SERVER)
    parser.add_argument("--backend", choices=("auto", "service", "direct", "fake"),
                        default=os.environ.get("CATCHFREE_BACKEND", "auto"),
                        help="auto prefers the service, falls back to direct")
    parser.add_argument("--socket", default=os.environ.get("CATCHFREE_SOCKET", DEFAULT_SOCKET),
                        help="path to the service socket (default %s)" % DEFAULT_SOCKET)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list", help="list the fleet")
    p.add_argument("--json", action="store_true",
                   help="the same rows as JSON on stdout, for scripts (one fleet call, getters only)")
    p.set_defaults(func=cmd_list)
    status = sub.add_parser("status", help="show the current connection")
    status.add_argument("--stats", action="store_true",
                        help="also show traffic counters and latency")
    status.set_defaults(func=cmd_status)
    disconnect = sub.add_parser("disconnect",
                                help="tear down the tunnel the service is holding")
    disconnect.add_argument("--note", metavar="TEXT",
                            help="after disconnecting, add this line to the device's "
                                 "Talk2M log. Without it nothing is written. The line "
                                 "is permanent and visible to everyone on the account.")
    disconnect.add_argument("--category", action="append", metavar="NAME",
                            help="log category for --note; repeatable. "
                                 "`catchfree log --categories` lists what this "
                                 "account defines.")
    disconnect.set_defaults(func=cmd_disconnect)
    device_log = sub.add_parser("log", help="show a device's Talk2M log")
    device_log.add_argument("device", nargs="?", help="device name or id")
    device_log.add_argument("--limit", type=int, default=DEVICE_LOG_LINES,
                            help="how many recent lines to show (default %d)"
                                 % DEVICE_LOG_LINES)
    device_log.add_argument("--categories", action="store_true",
                            help="list the log categories this account defines, "
                                 "instead of a device's log")
    device_log.add_argument("--note", metavar="TEXT",
                            help="write this line to the device's Talk2M log, instead "
                                 "of reading it. Without it, this command only reads. "
                                 "The standalone way to leave a note -- `disconnect "
                                 "--note` is the only other one, and that one requires "
                                 "a tunnel to tear down first. The line is permanent "
                                 "and visible to everyone on the account.")
    device_log.add_argument("--category", action="append", metavar="NAME",
                            help="log category for --note; repeatable. Defaults to "
                                 "USERLOG when omitted. `catchfree log --categories` "
                                 "lists what this account defines.")
    device_log.set_defaults(func=cmd_device_log)
    sub.add_parser("logout", help="end the Talk2M session (the service keeps running)") \
        .set_defaults(func=cmd_logout)
    dump = sub.add_parser("dump", help="dump everything the API exposes as JSON")
    dump.add_argument("-o", "--output", help="write to a file instead of stdout")
    dump.add_argument("--full", action="store_true",
                      help="add per-device calls (vpn endpoints, applications, tunnel measure)")
    dump.add_argument("--include-config", action="store_true",
                      help="with --full, also retrieve each Ewon's configuration (slow)")
    dump.add_argument("--language", default="en", help="language for firmware descriptions")
    dump.set_defaults(func=cmd_dump)
    connect = sub.add_parser("connect", help="open the tunnel to one device")
    connect.add_argument("device", help="device name or id")
    connect.add_argument("--wait", action="store_true",
                         help="stay attached and stream events until Ctrl-C, instead of "
                              "returning once the tunnel is up. No effect when the backend "
                              "owns the tunnel (--backend direct): that case blocks regardless.")
    connect.set_defaults(func=cmd_connect)
    web = sub.add_parser("web", help="serve the web UI on 127.0.0.1, in the "
                                     "background by default")
    web.add_argument("--no-browser", action="store_true",
                     help="print the URL instead of opening a browser "
                          "(for a headless box, or an SSH-forwarded port)")
    web_mode = web.add_mutually_exclusive_group()
    web_mode.add_argument("--foreground", action="store_true",
                          help="stay attached and serve until the last tab "
                               "closes, or Ctrl-C, instead of backgrounding")
    web_mode.add_argument("--open", action="store_true",
                          help="open a browser at the already-running server; "
                               "never starts one")
    web_mode.add_argument("--stop", action="store_true",
                          help="stop the running server")
    # No func=cmd_web here, unlike every subparser above: web is handled by its
    # own branch at the top of main(), before main()'s own shared credential
    # loading and auto-login (see main()'s early `if args.cmd == "web"`), so
    # nothing ever calls `args.func(backend, args)` for it. cmd_web() still
    # resolves credentials and attempts a login -- see its own docstring --
    # just through its own path rather than main()'s, because it needs a
    # different backend (never DirectBackend) and a different response to a
    # refusal (a login screen, not a parser.error()).
    gui = sub.add_parser("gui", help="the native desktop front end: a system "
                                     "tray icon and fleet window, in the "
                                     "background by default")
    gui.add_argument("--check", action="store_true",
                     help="report whether the desktop front end can run here "
                          "(the Qt binding, a display, a system tray) and exit, "
                          "without opening anything")
    gui_mode = gui.add_mutually_exclusive_group()
    gui_mode.add_argument("--foreground", action="store_true",
                          help="stay attached until Ctrl-C, instead of "
                               "backgrounding")
    gui_mode.add_argument("--open", action="store_true",
                          help="raise the window of the already-running gui; "
                               "never starts one")
    gui_mode.add_argument("--stop", action="store_true",
                          help="quit the running gui")
    # Same deal as `web` above: handled by main()'s own early branch, no func.
    # It additionally must never import anything from catchfree.desktop at
    # module scope -- see cmd_gui, and the spec's "Missing libraries must fail
    # softly": `import catchfree.cli` has to succeed on a box with no Qt at
    # all, and `catchfree --help` has to list `gui` there just the same.
    return parser


def make_backend(name, server, socket_path=DEFAULT_SOCKET, service_up=None):
    """Pick a backend.

    auto prefers the service, because it does not need root and its tunnel
    outlives this process. It falls back to direct so a bare box with no service
    installed still works.

    `service_up`, when the caller already knows the answer (main() probes once
    for its own root-check gate), is trusted instead of probing again here. Two
    separate probes of the same socket can disagree -- the service restarting
    in the gap between them -- and it is a non-root user who pays for that
    disagreement, landing in an in-process tunnel attempt instead of the
    intended "start the service or use root" message. Pass `None` to have this
    function probe for itself, which is what every existing caller does.
    """
    if name == "fake":
        return FakeBackend()
    if name == "service":
        return ServiceBackend(socket_path)
    if service_up is None:
        service_up = service_available(socket_path)
    if name == "auto":
        return ServiceBackend(socket_path) if service_up else DirectBackend(server)
    if service_up:
        # Talk2M has never been tested with two concurrent logins on one account,
        # and the account has a session quota. Going behind the service's back is
        # a deliberate act, not a default.
        print("warning: the catchfree service is running, but --backend direct was\n"
              "         asked for. This opens a second Talk2M session on the same\n"
              "         account, which is untested against the session quota.",
              file=sys.stderr)
    return DirectBackend(server)


def warn_stale_service(backend, rows=None, warned=None):
    """Print, at most once per `warned`, what an older catchfreed is missing.

    A no-op for anything that is not a ServiceBackend: skew is a property of
    talking to the daemon's socket, and DirectBackend/FakeBackend are always
    exactly this build, so there is nothing to compare them against. Also a
    no-op when hello() itself fails -- that is the service being unreachable,
    which already has its own error path elsewhere in this file (the root
    check in main(), or the refusal ServiceBackend itself raises), not this
    function's to report a second time.

    `rows`, when given, is a fleet the caller already fetched (cmd_list's own
    backend.fleet()) -- checking it here costs nothing beyond what the
    command was already doing, and is what lets a daemon whose fleet_rows()
    predates a field like `lastSeen` be named for that specifically, not just
    for a method it no longer has. Every other command passes nothing, and
    only ever learns about a missing method.

    `warned` is a single-element list this call both reads and writes --
    `[True]` once a warning has actually been printed through it -- so two
    checks within one invocation (main()'s generic one after args.func, and
    cmd_list's own with its fleet rows already in hand) can share one guard
    and still only ever print once, however many of them notice something.
    main() builds the list once, on `args`, and both call sites use it; the
    default here (a fresh list every call) is for a caller -- a test, most
    likely -- that only ever checks once and has no invocation to share it
    with.
    """
    if warned is None:
        warned = [False]
    if warned[0] or not isinstance(backend, ServiceBackend):
        return
    try:
        hello = backend.hello()
    except Talk2MError:
        return
    message = describe_skew(check_skew(hello, rows=rows))
    if message:
        warned[0] = True
        print(message, file=sys.stderr)


# -- commands

def _cell(value):
    """One table cell, flattened to something a terminal draws at its own length.

    A device name is free text, typed by whoever commissioned the site and
    often pasted from a spreadsheet, so a tab or a newline in one is ordinary
    rather than exotic. Both wreck a measured layout, and each in its own way:
    len() counts a tab as one character while the terminal expands it to the
    next tab stop, so every column after it shifts; a newline splits the row
    across two lines outright; a carriage return sends the cursor back to the
    start and overwrites what was already drawn. Accented characters are fine
    -- one code point, one cell -- which is why this replaces the control
    characters rather than trying to police the alphabet.

    Runs of whitespace collapse to one space and the ends are trimmed, so a
    name that arrives padded lines up with one that does not.
    """
    if value is None:
        return "-"
    text = value if isinstance(value, str) else str(value)
    # Anything C0 (tab, newline, carriage return and friends) plus DEL. Note
    # this deliberately does not touch the DATA -- only what is being drawn.
    text = "".join(" " if (ch < " " or ch == "\x7f") else ch for ch in text)
    return " ".join(text.split())


def table_width():
    """How many columns there are to draw into, or None when it does not matter.

    None when stdout is not a terminal. A table going into a pipe, a file or
    `grep` must be complete -- truncating there would corrupt data on its way
    somewhere else, and nothing is going to wrap it. COLUMNS is honoured by
    get_terminal_size(), which is what makes this testable without a tty.
    """
    if not sys.stdout.isatty():
        return None
    return shutil.get_terminal_size((80, 24)).columns


def fit_columns(header, cells, width, elastic, floor=8):
    """Shrink the elastic columns until the table fits `width`. -> widths.

    Measuring the columns from the data made every row align with every other
    row, which is right, and then the fleet grew a firmware, a last seen and a
    held-by column and the whole table grew past the terminal. Every line then
    wraps, and a wrapped line looks exactly like a misaligned one -- the same
    complaint the measuring was supposed to have fixed.

    Only `elastic` columns give way, longest first, and never below `floor`:
    a name is prose and survives losing its tail, while an address, a version
    or a status word is either complete or useless. Truncated text ends in a
    single-character ellipsis so a shortened value is never mistaken for a
    short one.
    """
    widths = [len(title) for title in header]
    for row in cells:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))
    if width is None:
        return widths

    def total():
        return sum(widths) + len(widths) - 1        # one space between columns

    while total() > width:
        # Take from whichever elastic column is currently widest; that keeps
        # two long columns shrinking together instead of one collapsing to
        # the floor while the other keeps its full width.
        candidates = [i for i in elastic if widths[i] > floor]
        if not candidates:
            return widths                            # nothing left to give
        widest = max(candidates, key=lambda i: widths[i])
        widths[widest] -= 1
    return widths


def drop_columns(header, cells, width, elastic, expendable):
    """Remove whole columns, least useful first, until the rest can fit.

    Shrinking the elastic columns is the first answer, but there is a width
    below which eight columns simply do not go: everything except a name is
    an address, a version or a status word, none of which survives being cut
    in half. Wrapping is not an option either -- a wrapped row is exactly the
    "wobbly table" this whole layout exists to avoid.

    So below that point, columns are dropped whole and in a stated order,
    rather than every column being squeezed into uselessness together.
    Returns (header, cells, elastic, dropped-titles).
    """
    keep = list(range(len(header)))
    dropped = []

    def fits(keep):
        # Ask what the layout would be AFTER shrinking, not before: dropping
        # a column that a few characters off a long name would have saved
        # throws away data for nothing.
        sub_elastic = tuple(keep.index(i) for i in elastic if i in keep)
        widths = fit_columns([header[i] for i in keep],
                             [[row[i] for i in keep] for row in cells],
                             width, sub_elastic)
        return sum(widths) + len(widths) - 1 <= width

    for index in expendable:
        if fits(keep):
            break
        if index not in keep:
            continue
        keep.remove(index)
        dropped.append(header[index])
    header = tuple(header[i] for i in keep)
    cells = [[row[i] for i in keep] for row in cells]
    elastic = tuple(keep.index(i) for i in elastic if i in keep)
    return header, cells, elastic, dropped


def format_table(header, rows, right=(), width=False, elastic=(), expendable=()):
    """Lay a table out to fit its own contents. Yields finished lines.

    Fixed widths were the whole problem: every column was sized for what the
    author expected, so one longer value -- a six-digit device id, a long site
    name, a dotted netmask -- pushed everything to its right out of true, and
    only for the rows that overflowed. That reads as a list that is "off by
    one sometimes", which is exactly what it is. Since the fleet is fully in
    hand before any of it is printed, measure instead of guess.

    Columns in `right` are right-aligned: ids and counts are numbers, and
    numbers line up by place value or they are harder to compare, not easier.
    The last column is never padded -- trailing whitespace on every line is
    invisible until it lands in a diff or a paste.

    Every cell is flattened first -- see `_cell`. Measuring is only half of
    staying aligned; the other half is that what was measured is what the
    terminal actually draws.

    `width` is the number of columns available: pass False to measure the
    terminal (and to leave a table that is going into a pipe untouched), None
    never to shrink, or an integer to fix it. `elastic` names the columns
    allowed to give way when it does not fit -- see `fit_columns`.
    """
    cells = [[_cell(value) for value in row] for row in rows]
    if width is False:
        width = table_width()
    if width is not None and expendable:
        header, cells, elastic, dropped = drop_columns(
            header, cells, width, elastic, expendable)
        if dropped:
            # Say what is not being shown. A column that silently vanishes on
            # a narrow terminal is a listing quietly lying about the fleet.
            print("note: %s hidden -- widen the terminal, or pipe this to see "
                  "every column" % ", ".join(dropped), file=sys.stderr)
    right = {index for index in right if index < len(header)}
    widths = fit_columns(header, cells, width, elastic)

    def clip(value, limit):
        # One character of ellipsis, so a value that was cut is visibly cut.
        return value if len(value) <= limit else value[:limit - 1] + "…"

    def lay_out(row):
        parts = []
        for index, value in enumerate(row):
            value = clip(value, widths[index])
            if index == len(row) - 1:
                parts.append(value)          # never padded: no trailing space
            elif index in right:
                parts.append(value.rjust(widths[index]))
            else:
                parts.append(value.ljust(widths[index]))
        return " ".join(parts)

    yield lay_out(header)
    for row in cells:
        yield lay_out(row)


def cmd_list(backend, args):
    # last seen trails status rather than sitting up by id/name: it qualifies
    # status ("online, seen 3m ago") more than it identifies the device, and
    # appending it keeps the id/name/vpn ip/lan columns readers already know
    # in the order they already know them. firmware sits just before status,
    # not after it: id/name/vpn ip/lan/firmware all describe what the device
    # *is* (network identity plus what it is running), fairly static between
    # one `list` and the next, while status/last seen describe what it is
    # *doing right now*. That also keeps status and last seen adjacent to
    # each other exactly as before, so a row a stale daemon built without
    # firmware fields at all -- see format_firmware's own docstring -- still
    # lines the two live columns up the same way it always has.
    fleet = backend.fleet()
    if getattr(args, "json", False):
        # For scripts (KegFleet polls this): exactly the rows the table below
        # is built from, nothing added and nothing fetched beyond the one
        # fleet() call. dump is not this -- it makes more calls and carries the
        # session block.
        print(json.dumps(fleet, default=json_default, ensure_ascii=False))
        return 0
    # held by trails every other column, appended rather than interleaved
    # among the "what it is doing right now" group (status/last seen) it
    # otherwise belongs with: it is the newest field here, and appending it
    # keeps every adjacency already documented above (firmware next to
    # status, status next to last seen) intact for a daemon whose
    # fleet_rows() predates connectedUsers holder objects, or the whole key,
    # entirely -- format_holders() already tolerates both, same as
    # format_firmware/format_last_seen do for their own fields.
    header = ("id", "name", "vpn ip", "lan", "firmware", "status", "last seen", "held by")
    rows = [(row["id"], row["name"], row.get("vpnIp") or "-", format_lan(row),
             format_firmware(row),
             "?" if row["status"] == "unknown" else row["status"],
             format_last_seen(row.get("lastSeen")),
             format_holders(row))
            for row in fleet]
    # Only name (1) and held by (7) may give way when the terminal is narrow.
    # A name is prose and still identifies the site once shortened; a person's
    # name likewise. Everything else is an address, a version or a status word
    # -- values that are either complete or misleading, never usefully partial.
    # Only name (1) and held by (7) may give way when the terminal is narrow.
    # A name is prose and still identifies the site once shortened; a person's
    # name likewise. Everything else is an address, a version or a status word
    # -- values that are either complete or misleading, never usefully partial.
    #
    # Below the width where shrinking those two is enough, whole columns go,
    # in this order: vpn ip first (it is "-" for every device but the one
    # connected), then firmware, then held by, then last seen. Never name,
    # status or lan -- what the site is called, whether it can be reached,
    # and which network you would land on are the reasons to run this at all.
    for line in format_table(header, rows, right={0}, elastic=(1, 7),
                             expendable=(2, 4, 7, 6)):
        print(line)
    # The one command that already has fleet rows in hand -- see
    # warn_stale_service's own docstring for why that matters: a missing key
    # like `lastSeen` can only be noticed here, never from hello() alone.
    # `args._skew_warned` is main()'s shared guard (see its own comment) --
    # sharing it is what stops main()'s own generic check, right after this
    # command returns, from printing a second, narrower warning about the
    # same daemon. getattr, not a plain attribute read: a caller driving this
    # command directly (a test, most likely) may hand it something other than
    # main()'s own args, with no such attribute at all -- warn_stale_service
    # already treats "no shared guard" (None) the same as "nothing to share
    # this with".
    warn_stale_service(backend, fleet, warned=getattr(args, "_skew_warned", None))


def cmd_status(backend, args):
    status = backend.status()
    device = status.get("device")
    if not device:
        print("idle")
        return
    print("connected to %s via %s dev %s" % (device.get("name"), status.get("gateway"),
                                             status.get("ifname")))
    for net in status.get("routes") or []:
        print("  route %s" % net)
    if args.stats:
        st = backend.stats()
        print("  traffic  in %s (%s)  out %s (%s)" % (
            format_bytes(st["rxBytes"]), format_rate(st["rxRate"]),
            format_bytes(st["txBytes"]), format_rate(st["txRate"])))
        if st["rtt"] is not None or st["loss"] is not None:
            # A reachable-but-silent gateway (every echo lost) has no rtt to
            # report but the loss percentage is exactly the diagnosis --stats
            # exists to give; gating the whole line on rtt alone would throw
            # that away.
            rtt = "-" if st["rtt"] is None else "%.1f" % st["rtt"]
            loss = "-" if st["loss"] is None else "%.1f" % st["loss"]
            print("  latency  %s ms  loss %s%%" % (rtt, loss))


def cmd_disconnect(backend, args):
    # Read the device out of the status BEFORE tearing the tunnel down. A
    # moment later the session is idle and there is nothing left to name, and
    # "disconnected" on its own is a poor thing to read when a fleet has
    # hundreds of sites in it and any of them could have been the one. The same
    # reading is also the only thing that still knows which device a --note
    # belongs to, for exactly the same reason -- hence `target` below, captured
    # here and used after the teardown.
    status = backend.status()
    was_connected = status.get("state") != "idle"
    device = status.get("device") or {}
    name = device.get("name") or device.get("id")
    target = device.get("id") if device.get("id") is not None else device.get("name")
    backend.disconnect()
    if was_connected and name is not None:
        print("disconnected %s" % name, file=sys.stderr)
    elif was_connected:
        # Connected, but the backend did not say to what. Better a plain word
        # than an invented name.
        print("disconnected", file=sys.stderr)
    else:
        # Through DirectBackend in particular this is a no-op -- there is no
        # tunnel to have been holding -- and saying "disconnected" regardless
        # would claim an action that never happened.
        print("nothing to disconnect", file=sys.stderr)
    _write_disconnect_note(backend, args, target, name, was_connected)


def _write_disconnect_note(backend, args, target, label, was_connected):
    """`--note`, after the tunnel is already down. The only write catchfree makes.

    Three things this must never do, all of them for the same reason -- a line
    written to a Talk2M device log is permanent, visible to everyone on the
    account, and (as far as the SDK exposes) cannot be deleted or edited:

    - fire without --note. No note, no call, not even a "session ended" line.
    - write text nobody typed. An empty or whitespace-only --note writes
      nothing (backend.log_message decides that, once, for every backend).
    - turn a failed note into a failed disconnect. The teardown has ALREADY
      happened by the time this runs, so every failure here is reported as
      exactly what it is: the tunnel is down, and the note is not saved.
      Hence the bare `except Exception` -- letting a Talk2MError out would
      reach main()'s handler, print "error: ..." and exit non-zero, which any
      script (and any person) would read as the disconnect having failed.
      The text is echoed back so it is not lost with the only copy of it.
    """
    note = log_message(getattr(args, "note", None))
    if not note:
        return
    categories = getattr(args, "category", None) or []
    if target is None:
        _note_not_saved(note, "there is no device to log it against", was_connected)
        return
    try:
        result = backend.add_device_log(target, note, categories=categories)
    except Exception as exc:                     # see the docstring
        _note_not_saved(note, str(exc), was_connected)
        return
    if result.get("written"):
        print("noted on %s" % (label if label is not None else result.get("deviceId")),
              file=sys.stderr)
    else:
        _note_not_saved(note, "the service declined to write it", was_connected)


def _note_not_saved(note, why, was_connected):
    """Say what happened to the tunnel AND that the note is not saved -- with the text.

    Both facts, in that order, because they are separate outcomes and only one
    of them failed. The text is echoed because this is the only copy of it: the
    person typed it into a shell that has already moved on, and there is nowhere
    on the account to read it back from.
    """
    print("warning: %s, but the note could not be saved: %s\n"
          "         %s"
          % ("the tunnel is down" if was_connected else "there was no tunnel to close",
             why, note), file=sys.stderr)


def cmd_device_log(backend, args):
    """`catchfree log <device>` -- Talk2M's own record for one site, read by
    default, written to with `--note`.

    Not `logs`: this is the account's permanent, server-side logbook, the same
    one eCatcher shows and writes to, not this client's connect-event stream.
    Lines go to stdout so the read can be piped and grepped; everything else
    (an empty log, a truncated one, a non-zero block code, a written note)
    goes to stderr for the same reason.

    `--note` is the standalone way to leave a note: until this task, the only
    write catchfree could make was `disconnect --note`, which means dropping a
    tunnel just to leave one, and made a write expensive to even test by hand.
    Every guard `disconnect --note` has applies here unchanged and for the
    same reasons (see backend.log_message / add_device_log): no text, no call;
    whitespace-only text is the same as no text; never retried; the message is
    exactly what was typed, never synthesised. The one difference from
    `disconnect --note`'s own _write_disconnect_note is that nothing has
    already succeeded by the time this runs -- there is no teardown to protect
    the report of -- so a failed write here is simply a failed command: the
    Talk2MError propagates to main()'s handler and this exits non-zero, same
    as a failed read just below would.
    """
    if getattr(args, "categories", False):
        for category in backend.log_categories():
            print(category)
        return
    if not args.device:
        # Raised rather than printed, so this exits non-zero like any other
        # refusal -- `catchfree log` with no argument did not show a log.
        raise Talk2MError("log needs a device name or id (or --categories)")
    note = log_message(getattr(args, "note", None))
    if note:
        categories = getattr(args, "category", None) or []
        result = backend.add_device_log(args.device, note, categories=categories)
        if result.get("written"):
            print("noted on %s" % args.device, file=sys.stderr)
        else:
            # log_message() above already refused blank/whitespace-only text
            # before add_device_log was ever called, so `written: False` here
            # would mean a backend declined a non-blank note on its own -- not
            # something either backend does today, but reported rather than
            # assumed impossible.
            print("warning: the note could not be saved", file=sys.stderr)
        return
    block = backend.device_log(args.device, limit=args.limit)
    # Newest first. Talk2M returns a block oldest-first, which is the right
    # order for reading a story and the wrong one for a terminal: the last
    # thing printed is what stays on screen, and what someone running this
    # wants to see without scrolling is what happened at that site most
    # recently, not what happened first.
    for line in reversed(block["lines"]):
        print(line)
    if not block["lines"]:
        print("no log entries for %s" % args.device, file=sys.stderr)
    if block["moreData"]:
        print("(more below; raise --limit to see further back)", file=sys.stderr)
    if block["code"]:
        # eCatcher only trusts `lines` when code == 0, so a caller has to be
        # able to see that this answer is a partial one.
        print("warning: Talk2M answered code %s%s" % (
            block["code"], ": %s" % block["message"] if block["message"] else ""),
            file=sys.stderr)


def cmd_logout(backend, _args):
    backend.logout()
    print("logged out", file=sys.stderr)


def cmd_dump(backend, args):
    out = backend.dump(full=args.full, include_config=args.include_config,
                       language=args.language)
    text = json.dumps(out, indent=2, sort_keys=False, default=json_default, ensure_ascii=False)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print("wrote %s (%.1f KB)" % (args.output, len(text) / 1024.0), file=sys.stderr)
    else:
        print(text)


def warn_if_adapter_busy():
    """On Windows there is one TAP adapter and eCatcher's service owns it while connected."""
    if not IS_WINDOWS:
        return
    out = subprocess.run(["tasklist", "/fi", "imagename eq openvpn.exe"],
                         capture_output=True, text=True).stdout.lower()
    if "openvpn.exe" in out:
        print("warning: openvpn.exe is already running (eCatcher connected?). The %s adapter can "
              "only\n         be held by one process -- disconnect eCatcher first, or expect an "
              "open_tun failure." % ECATCHER_TAP, file=sys.stderr)


def cmd_connect(backend, args):
    warn_if_adapter_busy()

    # Flipped once backend.connect() returns. Before that, openvpn's own log is
    # the only explanation a failed bring-up gets (TLS handshake, open_tun,
    # AUTH_FAILED, ...), so it prints unconditionally. Once the tunnel is up,
    # the steady-state stream is only interesting with --verbose.
    up = {"tunnel": False}

    def render(event):
        if event.step == "log":
            if not up["tunnel"] or args.verbose:
                print("  openvpn| %s" % event.message, file=sys.stderr)
            return
        if event.status == "start":
            return
        print("%s %s" % (STEP_GLYPH.get(event.status, " "), event.message), file=sys.stderr)

    backend.subscribe(render)
    # Only true once connect() has actually handed us a tunnel (or raised mid
    # sequence via Ctrl-C, which is ours to cancel). A refusal -- another
    # tunnel already up -- must not tear that other tunnel down through the
    # daemon's do_disconnect on the way out.
    ours = False
    try:
        status = backend.connect(args.device)
        ours = True
        up["tunnel"] = True
        device = status.get("device") or {}
        attached = args.wait or backend.owns_tunnel
        print("\nconnected. %s" % ("Ctrl-C to disconnect." if attached
                                   else "`catchfree disconnect` to tear it down."),
              file=sys.stderr)
        print("connected %s %s %s" % (device.get("name"), status.get("gateway"),
                                      status.get("ifname")), flush=True)
        if not attached:
            # The daemon holds the tunnel and outlives us, so there is nothing to
            # wait for -- and tearing it down on the way out is the opposite of
            # what the caller asked for.
            ours = False
            return
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        while backend.status().get("state") == "connected":
            time.sleep(1)
        # The session tore itself down -- openvpn died, or Talk2M dropped us.
        # Exit non-zero so a supervisor or a retry loop sees a failure.
        raise Talk2MError("the tunnel went down")
    except KeyboardInterrupt:
        # An interrupt during connect() cancels the attempt in flight, which is
        # ours to cancel even though connect() never returned.
        ours = True
        print("\ndisconnecting...", file=sys.stderr)
    finally:
        if ours:
            backend.disconnect()


def _resolve_web_backend(args, label="web"):
    """Credentials, then a backend -- shared by the --foreground and
    background-default paths of `catchfree web`, and by `catchfree gui`
    (both its shapes too). Returns (backend, account, user, password,
    error): on success `error` is None; on refusal `backend` is None and
    `error` is the message (unprefixed, exactly what used to follow
    "error: " here) describing why.

    `label` only names the subcommand in that refusal. The rule it describes
    is the same one for both front ends and is not negotiable per caller: a
    front end never runs as root.

    Nothing is printed in here, unlike every other refusal in this file: the
    background default needs to route this same text through a pipe to a
    process that has not detached yet, instead of to a stderr that is about
    to point at /dev/null, and printing it here as well as there would show
    it twice on the attached path (cmd_web_foreground/cmd_gui_foreground)
    that can print directly.

    That backend is never DirectBackend. The web UI must not run as root
    (CLAUDE.md; the GUI design doc) -- it serves HTTP on a loopback socket,
    which makes that rule stricter rather than looser -- so unlike
    make_backend()'s "auto", which is allowed to fall back to an in-process,
    privileged session when no service is reachable, this only ever offers
    ServiceBackend or, for development against canned data, FakeBackend.
    `--backend direct` is refused outright instead of silently downgraded to
    something else, so a mistake here fails loudly rather than quietly
    starting a root web server.

    Safe to call before a fork: everything below is synchronous and starts
    no thread of its own (FakeBackend.login() touches only in-process canned
    data, and ServiceBackend does not open its socket until first used --
    see service.py's _ensure()), which is what makes forking right after
    this call -- in cmd_web_background, or in cmd_gui_background by way of
    cmd_gui itself -- safe. `fork()` only reliably preserves the calling
    thread; anything already running on another thread at the moment of the
    call would vanish in the child, along with any lock it happened to be
    holding.
    """
    # Exactly what main() does for every other subcommand (same function,
    # same file-permission warning) -- web gets no special treatment here,
    # only a different place to call it from.
    stored = load_credentials(args.credentials)
    account, user, password = resolve_credentials(args, stored)

    if args.backend == "fake":
        # Logged in before the page opens, with FakeBackend's own canned
        # identity -- so a bare `catchfree web --backend fake` still opens
        # straight into the demo fleet on a box with no credentials file at
        # all. FakeBackend accepts any credentials at all and never calls
        # Talk2M, so if a full account/user/password DID resolve above (a
        # developer demoing this mode on a box that also has a real
        # ~/.catchfree.json), letting web_server.run() attempt its usual
        # auto-login with them is harmless -- it only relabels the same
        # canned fleet with a real account/user instead of
        # "demo-account"/"demo-user". The topbar's "fake data" marker is
        # what keeps the data itself honest either way; it is driven by the
        # backend kind, never by whose name is on the session.
        backend = FakeBackend()
        backend.login("demo-account", "demo-user", "demo")
        return backend, account, user, password, None
    if args.backend == "direct":
        return None, None, None, None, (
            "the %s subcommand never runs as a privileged in-process session.\n"
            "       start the service and use --backend service (the default), or use\n"
            "       the other subcommands to drive the API directly." % label)
    # "auto" or "service" -- both mean "the service, never direct" here.
    probe = service_probe(args.socket)
    if probe == "denied":
        return None, None, None, None, (
            "the catchfree service is running, but this user is not in the\n"
            "       catchfree group yet. Log out and back in to pick up a\n"
            "       fresh group membership (or run `newgrp catchfree`).")
    if probe != "up":
        return None, None, None, None, (
            "the catchfree service is not running.\n"
            "       start it: sudo systemctl start catchfreed")
    return ServiceBackend(args.socket), account, user, password, None


def cmd_web(args):
    """Handle `catchfree web`, standalone -- its own credential resolution, its
    own backend, its own login (attempted once, before the page opens).

    Shaped differently from every other cmd_* here on purpose: those all take
    `(backend, args)` and run after main() has already resolved credentials
    and logged in, because that is what a one-shot CLI command needs. The web
    UI used to need the opposite -- an interactive login screen, always shown,
    once the page opened -- so main() special-cases `args.cmd == "web"`
    before any of that, and this function does not receive a backend at all;
    it builds its own, or refuses to. What changed (see docs/superpowers/
    specs/2026-09-07-gui-over-loopback-http.md's "Credentials at startup",
    and the 2026-09-04 design it was always supposed to satisfy) is that a
    box already set up for the CLI -- ~/.catchfree.json, or CATCHFREE_ACCOUNT/
    _USER/_PASSWORD -- must not need a second, interactive setup for the web
    UI: credentials are resolved here exactly like every other subcommand
    resolves them, and handed to web_server.run() to attempt a login with
    before the browser ever sees a login screen. Missing or refused
    credentials still land on that screen -- see web_server.run()'s and
    Bridge.startup_login()'s own docstrings for how it explains itself.

    --foreground/--open/--stop (argparse's own mutually exclusive group; see
    build_parser) each get their own function below. There used to be a
    fourth, --daemon, and a bare default that ran attached; now the default
    IS what --daemon used to be (see cmd_web_background) and --foreground is
    what the bare default used to be. There is no alias for the old flag --
    nothing outside this machine depends on it, and keeping one would mean
    two spellings of the same thing forever.

    Returns an exit code rather than raising, same as main() itself, so
    every path -- an unreachable service, a browser that will not open --
    ends in a short message on stderr and a non-zero exit, never a traceback.
    """
    if args.stop:
        return cmd_web_stop(args)
    if args.open:
        return cmd_web_open(args)
    if args.foreground:
        return cmd_web_foreground(args)
    return cmd_web_background(args)


def _register_running(server):
    """Publish `server` in the URL file and arm SIGTERM to stop it cleanly.

    The one piece of bookkeeping `--open`/`--stop` need in order to find and
    act on a running server, and it is identical whichever of the two shapes
    that actually serve called it: `--foreground` (this runs in THIS
    process, on the terminal that started it) or the default, backgrounded
    one (this runs in the detached child; see _web_child). That symmetry is
    the point -- `catchfree web --stop` from another terminal must work the
    same way against either, and it can only do that if an attached server
    is just as discoverable, and just as willing to shut down on SIGTERM
    instead of the default disposition (which terminates the process without
    ever closing the socket, releasing the backend, or removing this file).

    Passed to web_server.run() as `ready`, so it runs after start() -- the
    socket is already listening -- and before anything is printed: a caller
    that finds this file must always be able to reach a server that is
    genuinely serving.
    """
    from .web import urlfile

    urlfile.write({"origin": server.origin, "token": server.token,
                  "pid": os.getpid()}, urlfile.WEB_FILENAME)
    signal.signal(signal.SIGTERM, lambda *_a: server.stop())


def cmd_web_foreground(args):
    """`catchfree web --foreground`: stay attached; Ctrl-C or `--stop` ends it.

    Everything `catchfree web` used to do with no flags at all: resolve
    credentials, log in, serve until the last tab closes or Ctrl-C is hit
    (web_server.run()'s own idle-exit and KeyboardInterrupt handling, both
    unchanged -- persistent defaults to False). The one addition is
    `_register_running`, via web_server.run()'s `ready` hook, which is what
    makes `catchfree web --stop`/`--open` from another terminal find this
    process at all -- without it an attached server would answer to Ctrl-C
    alone, and the spec calls for both commands to obey the same rule
    ("Ctrl-C stops an attached one; a backgrounded one needs --stop").

    Refused up front, before a socket is even opened, if a server -- attached
    or backgrounded -- already claims to be running: one URL file, one
    server, same as --stop and --open already assume.
    """
    from .web import server as web_server
    from .web import urlfile

    running = urlfile.find_running()
    if running is not None:
        print("error: catchfree web is already running at %s (pid %d).\n"
              "       stop it first: catchfree web --stop"
              % (running["origin"], running["pid"]), file=sys.stderr)
        return 1

    backend, account, user, password, error = _resolve_web_backend(args)
    if backend is None:
        print("error: %s" % error, file=sys.stderr)
        return 1
    try:
        return web_server.run(backend, open_browser=not args.no_browser,
                              account=account, user=user, password=password,
                              sms_code=args.sms_code, send_sms=args.send_sms,
                              ready=_register_running)
    finally:
        # Belt and suspenders with _register_running's own SIGTERM path:
        # WebServer.stop() knows nothing about this file (see that function's
        # docstring), so this covers a run() that raised before ever calling
        # `ready`, same as it always has covered the equivalent case for
        # --daemon (now cmd_web_background). A clean shutdown already
        # released the backend inside run() itself (WebServer.close() ->
        # Bridge.close() -> backend.release()); both backends tolerate a
        # second release(), so calling it unconditionally is the simpler and
        # still-safe choice.
        urlfile.remove()
        backend.release()


def cmd_web_background(args):
    """`catchfree web` with no mode flag: fork, detach, keep serving past this
    call. The default now that there is no separate --daemon flag to ask for
    it -- see cmd_web's own docstring.

    Refuses up front -- before any fork, on the terminal that ran the
    command -- if a server already claims to be running (urlfile.find_running(),
    which also clears out a stale file left by a killed process) or if
    credentials/backend resolution itself fails, so every refusal this
    command can produce lands somewhere a person can read it, never on a
    process that has already detached and closed its stderr.

    The fork is single, not the classic double: the child calls os.setsid()
    to leave the controlling terminal's session, which is all that matters
    here -- this process never opens a tty of its own, so the second fork
    daemons traditionally add (to guarantee they can never reacquire one) buys
    nothing. Once this function returns, the child -- still running, still
    serving -- is reparented to init like any other backgrounded process and
    reaped the same way, whenever it eventually exits; nothing here waits on
    it, and nothing needs to.

    A pipe, not a poll on the URL file, is how the child reports readiness:
    it writes one JSON line -- {"ok": true} once bound, the URL file written
    and SIGTERM wired to a clean stop, or {"ok": false, "message": "..."} if
    anything on the way there raised -- and closes its end. This function
    blocks on the other end until that line arrives or the pipe closes with
    nothing on it (the child died first). That is exactly the amount of
    blocking `catchfree web --foreground` already does before it prints
    anything -- see web_server.run()'s own docstring on startup_login running
    before start() -- backgrounding does not change how long the first login
    takes, only what happens to stdin/stdout/stderr once it is done.
    """
    if not hasattr(os, "fork"):
        print("error: catchfree web needs fork() to run in the background, "
              "which this platform does not provide.\n"
              "       run it attached instead: catchfree web --foreground",
              file=sys.stderr)
        return 1

    from .web import urlfile

    running = urlfile.find_running()
    if running is not None:
        print("error: catchfree web is already running at %s (pid %d).\n"
              "       stop it first: catchfree web --stop"
              % (running["origin"], running["pid"]), file=sys.stderr)
        return 1

    backend, account, user, password, error = _resolve_web_backend(args)
    if backend is None:
        print("error: %s" % error, file=sys.stderr)
        return 1

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        _web_child(write_fd, backend, account, user, password,
                  args.sms_code, args.send_sms)
        os._exit(0)

    os.close(write_fd)
    with os.fdopen(read_fd, "r", encoding="utf-8") as reader:
        line = reader.readline()
    if not line.strip():
        print("error: catchfree web exited before it finished starting; "
              "nothing is running.", file=sys.stderr)
        return 1
    try:
        status = json.loads(line)
    except ValueError:
        print("error: catchfree web sent an unreadable status while starting.",
              file=sys.stderr)
        return 1
    if not status.get("ok"):
        print("error: %s" % status.get("message", "failed to start"), file=sys.stderr)
        return 1
    published = urlfile.find_running()
    if published is None:
        print("error: catchfree web started but did not publish where it is.",
              file=sys.stderr)
        return 1
    print("catchfree web: %s" % urlfile.url(published))
    print("  running as pid %d; stop it with: catchfree web --stop" % published["pid"])
    return 0


def _web_child(write_fd, backend, account, user, password, sms_code, send_sms):
    """The detached process itself: the child side of cmd_web_background's fork.

    Runs as the sole thread of a brand new process -- signal.signal() below
    (inside _register_running) is only legal on a process's main thread, and
    immediately after a fork this thread is that. cmd_web_background calls
    this and then unconditionally os._exit()s, so nothing here ever returns
    to a caller that could use a return value: every outcome is reported
    through `write_fd`, once, as one JSON line -- never through
    stdout/stderr, which by the time web_server.run is called point at
    /dev/null, not the terminal that started this.
    """
    from .web import server as web_server
    from .web import urlfile

    try:
        os.setsid()
    except OSError:
        pass
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        if devnull > 2:
            os.close(devnull)
    except OSError:
        pass

    reported = []

    def _report(payload):
        if reported:
            return
        reported.append(True)
        try:
            os.write(write_fd, (json.dumps(payload) + "\n").encode("utf-8"))
        except OSError:
            pass
        try:
            os.close(write_fd)
        except OSError:
            pass

    def ready(server):
        # Publish and arm the clean stop, then -- and only then -- tell the
        # parent it can stop waiting: a caller acting on "ok" must find both
        # already true.
        _register_running(server)
        _report({"ok": True})

    try:
        web_server.run(backend, open_browser=False, echo=lambda _line: None,
                       account=account, user=user, password=password,
                       sms_code=sms_code, send_sms=send_sms,
                       persistent=True, ready=ready)
    except Exception as exc:
        _report({"ok": False, "message": str(exc)})
    finally:
        # Belt and suspenders with run()'s own finally (WebServer.close() ->
        # Bridge.close() -> backend.release(), same as the foreground path):
        # this covers the file even when run() raised before ever building a
        # server to close, and covers the pipe when neither ready() nor the
        # except above got a chance to (a signal landing at exactly the wrong
        # moment, say).
        urlfile.remove()
        backend.release()
        _report({"ok": False, "message": "exited before starting"})


def cmd_web_open(args):
    """`catchfree web --open`: reopen a browser at an already-running
    server. Never starts one: starting a server involves credentials and a
    Talk2M login, which must not happen as a side effect of "open a window"
    -- see build_parser's help text for this flag.
    """
    from .web import urlfile

    running = urlfile.find_running()
    if running is None:
        print("no catchfree web is running.\n"
              "       start one: catchfree web", file=sys.stderr)
        return 1
    target = urlfile.url(running)
    if not args.no_browser:
        try:
            webbrowser.open(target)
        except Exception:
            pass
    print("catchfree web: %s" % target)
    return 0


def cmd_web_stop(args):
    """`catchfree web --stop`: SIGTERM the running process, then confirm.

    Works the same whether that process is backgrounded or was started with
    --foreground: both register themselves the same way (_register_running)
    and both arm the same SIGTERM handler.

    Politely, not --stop-and-forget: this waits (briefly) for the pid to
    actually go away before saying so, and removes the URL file itself as a
    backstop -- the process's own shutdown already does (see _web_child's
    finally, and cmd_web_foreground's), but a --stop that raced a slower
    shutdown, or one aimed at a process that died some other way first, must
    not leave a stale file behind either.
    """
    from .web import urlfile

    running = urlfile.find_running()
    if running is None:
        print("no catchfree web is running.", file=sys.stderr)
        return 0
    pid = running["pid"]
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        urlfile.remove()
        print("no catchfree web is running.", file=sys.stderr)
        return 0
    deadline = time.time() + 5.0
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        print("warning: catchfree web (pid %d) did not stop within 5s" % pid,
              file=sys.stderr)
    urlfile.remove()
    print("catchfree web stopped.")
    return 0


def cmd_gui(args):
    """`catchfree gui`: the native desktop front end. -> an exit code.

    Same four-shape vocabulary as `catchfree web` -- a default that
    backgrounds, --foreground, --open, --stop -- dispatched the same way, with
    one difference forced by what each front end actually is. --stop and
    --open are handled FIRST, before anything from `catchfree.desktop` is
    imported: stopping a process or asking it to raise its own window needs
    no toolkit, and the spec is explicit that these two must keep working on
    a box with no PyQt6 installed at all (see qt.py's own module docstring,
    "Missing libraries must fail softly"). --check and the two shapes that
    actually start something (--foreground, and the background default) come
    after, and only they ever import `catchfree.desktop.qt` -- inside this
    function, never at module scope, for the same reason.

    THE FORK, for the background default, happens inside cmd_gui_background,
    and specifically BEFORE front_end.run() is ever called there -- that call
    is what builds the QApplication (inside tray.run(), via
    qt_module.application()), and a QApplication holds a live connection to
    the display server that a fork must not duplicate (see
    cmd_gui_background's own docstring for the detail). Importing PyQt6 itself
    -- which `desktop_qt.front_end()` below does, to prove the binding and a
    display are both there -- builds nothing and opens no connection, so it is
    safe on either side of that fork, and it has to happen HERE, in this
    (still single) process, so `Unavailable` (missing binding, no display) is
    reported on the terminal that ran the command rather than lost inside a
    child whose stderr is about to point at /dev/null.

    The backend is never DirectBackend: a desktop application must not run as
    root, so `--backend direct` is refused outright rather than quietly
    downgraded (same shared refusal `web` uses -- see _resolve_web_backend).

    The order below is deliberate past the stop/open split, too: the Qt check
    comes before the "already running" check, which comes before the backend,
    so someone over SSH on a box with no daemon and no PyQt6 is told about the
    missing front end -- what they asked for -- rather than about a gui
    already running, or a service that would not have helped them.
    """
    if args.stop:
        return cmd_gui_stop(args)
    if args.open:
        return cmd_gui_open(args)

    from .desktop import qt as desktop_qt

    if args.check:
        return desktop_qt.check(verbose=args.verbose)

    try:
        front_end = desktop_qt.front_end()
    except desktop_qt.Unavailable as exc:
        print("error: %s" % exc, file=sys.stderr)
        return desktop_qt.EXIT_UNAVAILABLE

    from .web import urlfile

    running = urlfile.find_running_gui()
    if running is not None:
        print("error: catchfree gui is already running (pid %d).\n"
              "       stop it first: catchfree gui --stop"
              % running["pid"], file=sys.stderr)
        return 1

    backend, account, user, password, error = _resolve_web_backend(args, label="gui")
    if backend is None:
        print("error: %s" % error, file=sys.stderr)
        return 1

    if args.foreground:
        return cmd_gui_foreground(args, front_end, backend, account, user, password)
    return cmd_gui_background(args, front_end, backend, account, user, password)


def _stored_credentials(args):
    """-> a callable re-resolving (account, user, password) the way startup did.

    What the tray logs in AGAIN with, after the session ends under it (see
    tray.Tray._watch_session). Re-read on every call rather than captured
    here, so the tray never holds the password between logins, and a password
    changed in ~/.catchfree.json since startup is the one used.
    """
    return lambda: resolve_credentials(args, load_credentials(args.credentials))


def _register_gui_running(tray):
    """Publish this gui in the URL-file directory, as `gui.json`.

    Shared by --foreground (called in this very process, on the terminal
    that ran it) and the background default (called in the detached child;
    see _gui_child) -- same shape as web's own _register_running, and the
    same reason: `--stop`/`--open` must work identically against either.
    Only a pid is written -- there is no URL, and no capability token to keep
    out of `ps`: signalling a process is already scoped to processes this uid
    owns, by the kernel's own kill(2) check, so a second, application-level
    secret would defend against nothing this file's 0600 mode does not
    already cover. See urlfile.py's module docstring ("Two front ends, one
    mechanism") for why that reasoning does not extend to the web server,
    which is reachable over a socket any local process can open.

    Unlike web's _register_running, this installs no signal handler: SIGTERM
    and SIGUSR1 are wired unconditionally by tray.run() itself, the same way
    it has always wired SIGINT (see tray.py's _wire_signals) -- there is
    nothing here for this function to arm.
    """
    from .web import urlfile

    urlfile.write_gui(os.getpid())


def cmd_gui_foreground(args, front_end, backend, account, user, password):
    """`catchfree gui --foreground`: stay attached; Ctrl-C or `--stop` ends it.

    Shaped like cmd_web_foreground: publish the pid (_register_gui_running,
    via tray.run()'s own `ready` hook) so another terminal can find and
    signal this one, then run in THIS process -- no fork, and none needed,
    because nothing has built a QApplication yet at the point this is called
    (see cmd_gui's own docstring).
    """
    from .desktop import qt as desktop_qt
    from .web import urlfile

    try:
        return front_end.run(backend, account=account, user=user, password=password,
                             sms_code=args.sms_code, send_sms=args.send_sms,
                             verbose=args.verbose, web_argv=_web_argv(args),
                             ready=_register_gui_running,
                             credentials=_stored_credentials(args))
    except desktop_qt.Unavailable as exc:
        # The one failure mode qt.application() can still raise at this
        # point -- see tray.run()'s own docstring -- same handling cmd_gui
        # used to give it before this shape split in two.
        print("error: %s" % exc, file=sys.stderr)
        return desktop_qt.EXIT_UNAVAILABLE
    finally:
        urlfile.remove_gui()
        backend.release()


def cmd_gui_background(args, front_end, backend, account, user, password):
    """`catchfree gui` with no mode flag: fork, detach, keep running past this
    call. The default now that there is no separate flag to ask for it -- see
    cmd_gui's own docstring, which is also where the "fork before
    QApplication" rule is spelled out in full.

    THE FORK HAPPENS HERE, and nothing below it touches Qt beyond what has
    already run in this (still single) process: `front_end` (the `tray`
    module) was imported by cmd_gui before this was ever called, and
    importing it builds no QApplication. `front_end.run()` -- the call that
    does -- is only ever made from the CHILD, inside _gui_child, strictly
    after os.fork() has returned there.

    Otherwise identical in shape to cmd_web_background: a pipe carries one
    JSON line of readiness back from the child (written once the icon/window
    are up and the pid is published -- see _gui_child's `ready`), this
    function blocks on it, and every message matches web's own wording with
    "web" swapped for "gui".
    """
    if not hasattr(os, "fork"):
        print("error: catchfree gui needs fork() to run in the background, "
              "which this platform does not provide.\n"
              "       run it attached instead: catchfree gui --foreground",
              file=sys.stderr)
        return 1

    from .web import urlfile

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_fd)
        _gui_child(write_fd, front_end, backend, account, user, password,
                  args.sms_code, args.send_sms, args.verbose, _web_argv(args),
                  credentials=_stored_credentials(args))
        os._exit(0)

    os.close(write_fd)
    with os.fdopen(read_fd, "r", encoding="utf-8") as reader:
        line = reader.readline()
    if not line.strip():
        # Deliberately terse: the child kept stderr until it was up (see
        # _gui_child), so if it had anything to say -- a missing plugin, no
        # display -- it has already said it, on this same terminal, just
        # above. Repeating "it failed" underneath that is noise; the one fact
        # worth adding is that nothing was left running.
        print("error: catchfree gui did not start; nothing is running.",
              file=sys.stderr)
        return 1
    try:
        status = json.loads(line)
    except ValueError:
        print("error: catchfree gui sent an unreadable status while starting.",
              file=sys.stderr)
        return 1
    if not status.get("ok"):
        print("error: %s" % status.get("message", "failed to start"), file=sys.stderr)
        return 1
    published = urlfile.find_running_gui()
    if published is None:
        print("error: catchfree gui started but did not publish where it is.",
              file=sys.stderr)
        return 1
    print("catchfree gui: running as pid %d" % published["pid"])
    print("  raise the window: catchfree gui --open")
    print("  stop it: catchfree gui --stop")
    return 0


def _gui_child(write_fd, front_end, backend, account, user, password,
               sms_code, send_sms, verbose, web_argv, credentials=None):
    """The detached process itself: the child side of cmd_gui_background's
    fork. Shaped like _web_child -- see that function for what each setup
    step (setsid, the /dev/null redirects, the single-line pipe protocol) is
    for. The one thing genuinely different is where the QApplication gets
    built: `front_end.run()` below is that call, and it happens ONLY here, in
    the child, never in the parent -- see cmd_gui's own docstring.
    """
    from .web import urlfile

    try:
        os.setsid()
    except OSError:
        pass
    # stdin and stdout go now; STDERR STAYS until the front end has actually
    # started. Qt's answer to an unusable platform plugin is qFatal(), which
    # ABORTS the process -- it does not raise, so the `except` below never runs
    # and nothing is ever written to the pipe. The only thing that can still
    # say what happened is the fatal guard's own line on stderr (see
    # desktop/qt.py), and silencing fd 2 here threw that away: the command
    # reported "exited before it finished starting" while the sentence naming
    # the missing piece went to /dev/null. Detaching a process must not cost
    # the reason it failed to detach.
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        if devnull > 2:
            os.close(devnull)
    except OSError:
        pass

    def _silence_stderr():
        """Once it is running, a background process has no business on a terminal."""
        try:
            quiet = os.open(os.devnull, os.O_RDWR)
            os.dup2(quiet, 2)
            if quiet > 2:
                os.close(quiet)
        except OSError:
            pass

    reported = []

    def _report(payload):
        if reported:
            return
        reported.append(True)
        try:
            os.write(write_fd, (json.dumps(payload) + "\n").encode("utf-8"))
        except OSError:
            pass
        try:
            os.close(write_fd)
        except OSError:
            pass

    def ready(tray):
        _register_gui_running(tray)
        _report({"ok": True})
        _silence_stderr()

    try:
        front_end.run(backend, account=account, user=user, password=password,
                      sms_code=sms_code, send_sms=send_sms, verbose=verbose,
                      web_argv=web_argv, ready=ready, credentials=credentials)
    except Exception as exc:
        _report({"ok": False, "message": str(exc)})
    finally:
        urlfile.remove_gui()
        backend.release()
        _report({"ok": False, "message": "exited before starting"})


def cmd_gui_open(args):
    """`catchfree gui --open`: ask an already-running gui to raise its window.

    Never starts one -- same rule as `web --open`. NEEDS NO QT, and imports
    none: raising a window that belongs to another process cannot be done by
    reaching into it and calling activateWindow() from here -- a second
    process holds no reference to the first one's QWindow at all, and even if
    it somehow did, Wayland restricts activation requests to a window's own
    process (see window.py's raise_window() docstring: activateWindow() is
    already only a REQUEST for a window raising itself). So this asks the
    process that owns the window to do it: SIGUSR1, which tray.run() wires,
    unconditionally, straight to Tray.show_window() -- the same call a left
    click on the icon already makes (see tray.py's _wire_signals).

    THE HONEST LIMIT: what happens next is still bounded by the same Wayland
    rule. On Plasma the window comes up and, if it cannot take focus outright,
    its taskbar entry is marked as demanding attention -- which is what
    raise_window() already documents for the ordinary, same-process case.
    Under a compositor that requires a fresh, input-driven activation token
    before ANY window may take focus (GNOME's mutter is the strict example),
    a request with no such token attached -- which is exactly what a signal
    handler firing outside of any user input produces -- can be silently
    downgraded further, to "raised but not focused", or ignored outright.
    There is no stronger guarantee available from outside the process that
    owns the window, and this function does not claim one.
    """
    from .web import urlfile

    if not hasattr(signal, "SIGUSR1"):
        print("error: catchfree gui --open needs SIGUSR1, which this platform "
              "does not provide.", file=sys.stderr)
        return 1
    running = urlfile.find_running_gui()
    if running is None:
        print("no catchfree gui is running.\n"
              "       start one: catchfree gui", file=sys.stderr)
        return 1
    try:
        os.kill(running["pid"], signal.SIGUSR1)
    except ProcessLookupError:
        urlfile.remove_gui()
        print("no catchfree gui is running.\n"
              "       start one: catchfree gui", file=sys.stderr)
        return 1
    print("catchfree gui: asked pid %d to raise its window." % running["pid"])
    return 0


def cmd_gui_stop(args):
    """`catchfree gui --stop`: SIGTERM the running gui, then confirm.

    Shaped exactly like cmd_web_stop -- see that function for why this waits
    (briefly) for the pid to actually go away, and removes the file itself as
    a backstop even though the process's own shutdown already does (see
    _gui_child's finally, and cmd_gui_foreground's).
    """
    from .web import urlfile

    running = urlfile.find_running_gui()
    if running is None:
        print("no catchfree gui is running.", file=sys.stderr)
        return 0
    pid = running["pid"]
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        urlfile.remove_gui()
        print("no catchfree gui is running.", file=sys.stderr)
        return 0
    deadline = time.time() + 5.0
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        print("warning: catchfree gui (pid %d) did not stop within 5s" % pid,
              file=sys.stderr)
    urlfile.remove_gui()
    print("catchfree gui stopped.")
    return 0


def _web_argv(args):
    """The global flags the tray should hand a `catchfree web --daemon` it starts.

    Three, and never more: which socket, which backend, which credentials
    FILE. The account, the user and above all the password are deliberately
    absent -- argv is readable by every process this user owns, via ps and
    /proc -- and they are not needed: the child resolves them itself from that
    file or from CATCHFREE_*, exactly as a hand-typed `catchfree web` would.
    """
    return ["--credentials", args.credentials, "--socket", args.socket,
            "--backend", args.backend]


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "web":
        return cmd_web(args)
    if args.cmd == "gui":
        return cmd_gui(args)

    stored = load_credentials(args.credentials)
    account, user, password = resolve_credentials(args, stored)
    if not (account and user and password):
        parser.error("no credentials: set CATCHFREE_ACCOUNT/_USER/_PASSWORD, or write %s\n"
                     '       {"account": "...", "user": "...", "password": "..."}'
                     % args.credentials)
    # Probed once, here, and threaded through everything that needs the answer.
    # The root-check gate below and make_backend's own "auto" choice used to each
    # open the socket themselves; two probes of the same socket can disagree if
    # the service starts, stops, or restarts in the gap between them, and the
    # disagreement is not symmetric -- it is a non-root user who slips past the
    # root check and then lands in an in-process tunnel attempt, failing deep in
    # TAP/route setup instead of getting the intended message.
    service_up = None
    if args.backend in ("auto", "direct"):
        service_up = service_available(args.socket)
    if args.cmd == "connect" and args.backend == "direct" and not is_admin():
        parser.error("connect needs %s (TAP device and routes), or a running service"
                     % ("an elevated shell (Run as Administrator)" if IS_WINDOWS else "root"))
    if args.cmd == "connect" and args.backend == "auto" \
            and not service_up and not is_admin():
        # service_up alone cannot tell "nobody home" from "the service is right
        # there but this user isn't authorized yet" -- both collapse to False.
        # A second, narrow probe here (only reached once we already know we are
        # about to refuse) tells them apart so the message points at the actual
        # fix instead of at a service that is already running.
        if service_probe(args.socket) == "denied":
            parser.error("the catchfree service is running, but this user is not in the\n"
                         "       catchfree group yet. Log out and back in to pick up a\n"
                         "       fresh group membership (or run `newgrp catchfree`).")
        parser.error("connect needs root, or the catchfree service running.\n"
                     "       start it: sudo systemctl start catchfreed")

    backend = make_backend(args.backend, args.server or ACCOUNT_SERVER, args.socket, service_up)
    # One guard, shared by every warn_stale_service() call this invocation
    # makes -- see that function's own docstring for why a single-element
    # list rather than a bool. Hung off `args` (an ordinary object, and a
    # fresh one every call to main()) rather than a module-level flag: a
    # module global would leak between commands in the same process --
    # exactly the tests that stand up main() more than once -- where each
    # `catchfree` invocation on a real command line is already its own
    # process and would never have shared one anyway.
    args._skew_warned = [False]
    try:
        result = backend.login(account, user, password,
                               sms_code=args.sms_code, send_sms=args.send_sms)
        if result.status == "two_step_required":
            raise Talk2MError(describe_two_step(result.two_step, args.send_sms))
        # stderr, so `dump` can be piped as clean JSON
        print("logged in as user %s on account %s" % (result.user_id, account), file=sys.stderr)
        args.func(backend, args)
        # Generic, for every command: cmd_list already ran its own check above
        # (with its fleet rows in hand), so this is a no-op for it -- the
        # shared guard has already fired. For everything else, this is the
        # only chance to notice a missing method like `stats`, which no other
        # command ever fetches on its own.
        warn_stale_service(backend, warned=args._skew_warned)
    except (Talk2MError, ssl.SSLError, xmlrpc.client.ProtocolError, OSError) as exc:
        fault = getattr(exc, "fault", None)
        if fault is not None:
            print("error: %s (code %s)" % (exc, fault.code), file=sys.stderr)
            if fault.hint:
                print("       %s" % fault.hint, file=sys.stderr)
        else:
            print("error: %s" % exc, file=sys.stderr)
        return 1
    finally:
        # Not logout(): through ServiceBackend that is an RPC to the daemon's
        # do_logout, which would tear down the session -- and the tunnel -- that
        # another terminal may be holding. release() means "I am done with this
        # backend object", not "end the session"; only the `logout` subcommand
        # means the latter.
        backend.release()
    return 0


def describe_two_step(two_step, send_sms):
    detail = []
    if two_step.get("isWrongTwoStepAuthenticationCode"):
        detail.append("the code was wrong")
    if two_step.get("remainingAttemptCount") is not None:
        detail.append("%s attempts left" % two_step["remainingAttemptCount"])
    if two_step.get("primaryPhoneNumberTail"):
        detail.append("phone ending %s" % two_step["primaryPhoneNumberTail"])
    return ("this account requires two-step authentication%s.\n"
            "       Re-run with --send-sms to have a code sent, then --sms-code <code>.\n"
            "       For unattended use, create a Talk2M user without 2FA."
            % (" (%s)" % ", ".join(detail) if detail else ""))

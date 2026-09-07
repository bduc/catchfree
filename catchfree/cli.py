"""The command line: argv in, backend calls, text out. No protocol, no openvpn."""

import argparse
import json
import os
import signal
import ssl
import subprocess
import sys
import time
import xmlrpc.client

from .backend import DirectBackend, FakeBackend
from .dump import json_default
from .errors import Talk2MError
from .protocol import ACCOUNT_SERVER
from .service import DEFAULT_SOCKET, ServiceBackend, service_available, service_probe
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
    sub.add_parser("list", help="list the fleet").set_defaults(func=cmd_list)
    status = sub.add_parser("status", help="show the current connection")
    status.add_argument("--stats", action="store_true",
                        help="also show traffic counters and latency")
    status.set_defaults(func=cmd_status)
    sub.add_parser("disconnect", help="tear down the tunnel the service is holding") \
        .set_defaults(func=cmd_disconnect)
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
    gui = sub.add_parser("gui", help="serve the GUI on 127.0.0.1 and open a browser")
    gui.add_argument("--no-browser", action="store_true",
                     help="print the URL and wait, instead of opening a browser "
                          "(for a headless box, or an SSH-forwarded port)")
    # No func=cmd_gui here, unlike every subparser above: gui is handled by its
    # own branch at the top of main(), before main()'s own shared credential
    # loading and auto-login (see main()'s early `if args.cmd == "gui"`), so
    # nothing ever calls `args.func(backend, args)` for it. cmd_gui() still
    # resolves credentials and attempts a login -- see its own docstring --
    # just through its own path rather than main()'s, because it needs a
    # different backend (never DirectBackend) and a different response to a
    # refusal (a login screen, not a parser.error()).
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


# -- commands

def cmd_list(backend, _args):
    print("%-6s %-28s %-16s %-18s %s" % ("id", "name", "vpn ip", "lan", "status"))
    for row in backend.fleet():
        lan = "%s/%s" % (row.get("lanIp") or "-", row.get("subnetMask") or "-")
        status = "?" if row["status"] == "unknown" else row["status"]
        print("%-6s %-28s %-16s %-18s %s"
              % (row["id"], row["name"], row.get("vpnIp") or "-", lan, status))


def format_bytes(value):
    """Human-readable byte count. `None` (not measured) renders as "-", never "0".

    The unit is chosen on the value rounded to the one decimal place actually
    printed, not on the raw float -- 1048575 bytes is 1023.999... KiB, and
    printing that unrounded would pick "KiB" and then display "1024.0 KiB",
    a magnitude that has already spilled into the next unit up.
    """
    if value is None:
        return "-"
    scaled = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if unit == "TiB" or round(scaled, 1) < 1024:
            return "%d B" % scaled if unit == "B" else "%.1f %s" % (scaled, unit)
        scaled /= 1024.0


def format_rate(value):
    return "-" if value is None else "%s/s" % format_bytes(value)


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


def cmd_disconnect(backend, _args):
    was_connected = backend.status().get("state") != "idle"
    backend.disconnect()
    if was_connected:
        print("disconnected", file=sys.stderr)
    else:
        # Through DirectBackend in particular this is a no-op -- there is no
        # tunnel to have been holding -- and saying "disconnected" regardless
        # would claim an action that never happened.
        print("nothing to disconnect", file=sys.stderr)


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


def cmd_gui(args):
    """Handle `catchfree gui`, standalone -- its own credential resolution, its
    own backend, its own login (attempted once, before the page opens).

    Shaped differently from every other cmd_* here on purpose: those all take
    `(backend, args)` and run after main() has already resolved credentials
    and logged in, because that is what a one-shot CLI command needs. The GUI
    used to need the opposite -- an interactive login screen, always shown,
    once the page opened -- so main() special-cases `args.cmd == "gui"`
    before any of that, and this function does not receive a backend at all;
    it builds its own, or refuses to. What changed (see docs/superpowers/
    specs/2026-09-07-gui-over-loopback-http.md's "Credentials at startup",
    and the 2026-09-04 design it was always supposed to satisfy) is that a
    box already set up for the CLI -- ~/.catchfree.json, or CATCHFREE_ACCOUNT/
    _USER/_PASSWORD -- must not need a second, interactive setup for the GUI:
    credentials are resolved here exactly like every other subcommand
    resolves them, and handed to gui_server.run() to attempt a login with
    before the browser ever sees a login screen. Missing or refused
    credentials still land on that screen -- see gui_server.run()'s and
    Bridge.startup_login()'s own docstrings for how it explains itself.

    That backend is never DirectBackend. The GUI must not run as root
    (CLAUDE.md; the GUI design doc) -- it now serves HTTP on a loopback
    socket, which makes that rule stricter rather than looser -- so unlike
    make_backend()'s "auto", which is allowed to fall back to an in-process,
    privileged session when no service is reachable, this only ever offers
    ServiceBackend or, for development against canned data, FakeBackend.
    `--backend direct` is refused outright instead of silently downgraded to
    something else, so a mistake here fails loudly rather than quietly
    starting a root GUI.

    Returns an exit code rather than raising, same as main() itself, so
    every path -- an unreachable service, a browser that will not open --
    ends in a short message on stderr and a non-zero exit, never a traceback.
    """
    from .gui import server as gui_server

    # Exactly what main() does for every other subcommand below (same
    # function, same file-permission warning) -- gui gets no special
    # treatment here, only a different place to call it from.
    stored = load_credentials(args.credentials)
    account, user, password = resolve_credentials(args, stored)

    if args.backend == "fake":
        # Logged in before the page opens, with FakeBackend's own canned
        # identity -- so a bare `catchfree gui --backend fake` still opens
        # straight into the demo fleet on a box with no credentials file at
        # all, exactly as before this task. FakeBackend accepts any
        # credentials at all and never calls Talk2M, so if a full
        # account/user/password DID resolve below (a developer demoing this
        # mode on a box that also has a real ~/.catchfree.json), letting
        # gui_server.run() attempt its usual auto-login with them is
        # harmless -- it only relabels the same canned fleet with a real
        # account/user instead of "demo-account"/"demo-user" -- and it is
        # what lets this exact code path (credentials file in, auto-login
        # attempted, snapshot exposes account/user and never password) be
        # exercised end to end without a daemon, root, or a network call.
        # The topbar's "fake data" marker is what keeps the data itself
        # honest either way; it is driven by the backend kind, never by
        # whose name is on the session.
        backend = FakeBackend()
        backend.login("demo-account", "demo-user", "demo")
    elif args.backend == "direct":
        print("error: the gui subcommand never runs as a privileged in-process session.\n"
              "       start the service and use --backend service (the default), or use\n"
              "       the other subcommands to drive the API directly.", file=sys.stderr)
        return 1
    else:  # "auto" or "service" -- both mean "the service, never direct" here
        probe = service_probe(args.socket)
        if probe == "denied":
            print("error: the catchfree service is running, but this user is not in the\n"
                  "       catchfree group yet. Log out and back in to pick up a\n"
                  "       fresh group membership (or run `newgrp catchfree`).",
                  file=sys.stderr)
            return 1
        if probe != "up":
            print("error: the catchfree service is not running.\n"
                  "       start it: sudo systemctl start catchfreed", file=sys.stderr)
            return 1
        backend = ServiceBackend(args.socket)

    try:
        return gui_server.run(backend, open_browser=not args.no_browser,
                              account=account, user=user, password=password,
                              sms_code=args.sms_code, send_sms=args.send_sms)
    finally:
        # A clean shutdown already released this backend, inside run()
        # itself: GuiServer.close() -> Bridge.close() -> backend.release()
        # (see bridge.py). This is for the paths that do not get that far --
        # a socket that cannot be bound, say. Both backends tolerate a second
        # release() (ServiceBackend.close() and FakeBackend.logout() are each
        # idempotent), so calling it unconditionally, rather than tracking
        # whether run() already did, is the simpler and still-safe choice.
        backend.release()


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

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
    try:
        result = backend.login(account, user, password,
                               sms_code=args.sms_code, send_sms=args.send_sms)
        if result.status == "two_step_required":
            raise Talk2MError(describe_two_step(result.two_step, args.send_sms))
        # stderr, so `dump` can be piped as clean JSON
        print("logged in as user %s on account %s" % (result.user_id, account), file=sys.stderr)
        args.func(backend, args)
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

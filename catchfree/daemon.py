"""The privileged service: owns the Talk2M session and the tunnel.

Runs as root because creating a tap device and writing the route table need
CAP_NET_ADMIN. Nothing else here needs privilege, and nothing outside the standard
library is imported -- see the dependency boundary in CLAUDE.md.

The daemon is a thin skin over the Backend interface rather than a reimplementation
of it: the methods it exposes on the socket are Backend's methods, so production
wraps DirectBackend and tests wrap FakeBackend.
"""

import argparse
import os
import queue
import signal
import socket
import socketserver
import struct
import sys
import threading
import time
from typing import NamedTuple

from . import rpc
from . import __version__
from .backend import DEVICE_LOG_LINES, DirectBackend, idle_status
from .errors import Fault, Talk2MError
from .service import DEFAULT_SOCKET, METHODS, PACKAGE_BUILD
from .session import State

IDLE_TIMEOUT = 1800          # 30 minutes with no tunnel and no activity
EVENT_QUEUE = 256            # per connection

# METHODS itself lives in service.py now, not here: it is the client side of
# this same wire contract that needs it too, to know what a daemon's hello()
# SHOULD list -- see service.py's own "version/capability skew" section and
# CLAUDE.md's trap entry on the installed daemon going stale. Importing it
# rather than defining a second copy is what keeps "what do_hello reports"
# and "what a client checks hello() against" from ever drifting apart on
# their own.


class Peer(NamedTuple):
    pid: int
    uid: int
    gid: int


class Subscriber:
    """A bounded mailbox for one connection.

    put() never blocks and never raises: it runs on ConnectSession's pump thread,
    the one draining openvpn's stdout, so a front-end that stops reading must lose
    old events rather than stall the tunnel.
    """

    def __init__(self, maxsize=EVENT_QUEUE):
        self._queue = queue.Queue(maxsize)
        self.dropped = 0

    def put(self, payload):
        try:
            self._queue.put_nowait(payload)
            return
        except queue.Full:
            pass
        try:
            self._queue.get_nowait()
        except queue.Empty:
            pass
        self.dropped += 1
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            pass

    def get(self, timeout=None):
        """The next payload, or None if nothing arrived in time."""
        try:
            return self._queue.get(timeout=timeout) if timeout else self._queue.get_nowait()
        except queue.Empty:
            return None


def _event_frame(event):
    return {"step": event.step, "status": event.status,
            "message": event.message, "detail": event.detail}


class Service:
    """Shared state: one Backend, one owner, one short-lived lock.

    The lock guards session lifecycle (the backend object, the owner, the secrets)
    and nothing else. It is deliberately not held across connect: ConnectSession is
    already correctly locked internally and its status() is lock-free, and holding a
    lock here across a 60-second connect would block every status poll.

    Access policy: `hello` answers anyone in the group and reveals the owner; `status`
    answers anyone but is redacted for non-owners; every method that returns account
    data (`fleet`, `logs`, `dump`) or touches the session (`connect`, `disconnect`,
    `logout`) requires being the owner.
    """

    def __init__(self, backend_factory=None, idle_timeout=IDLE_TIMEOUT, clock=time.time):
        self._new_backend = backend_factory or (lambda: DirectBackend())
        self._backend = None
        self._lock = threading.RLock()
        self._owner = None
        self._secrets = []
        self._authenticating = False
        self._subscribers = []
        self._idle_timeout = idle_timeout
        self._clock = clock
        self._last_activity = clock()

    # -- properties

    @property
    def owner(self):
        with self._lock:
            return self._owner

    def secrets(self):
        """A snapshot of what must not leave the process."""
        with self._lock:
            return list(self._secrets)

    # -- subscribers

    def add_subscriber(self, maxsize=EVENT_QUEUE):
        sub = Subscriber(maxsize)
        with self._lock:
            self._subscribers.append(sub)
        return sub

    def subscribe(self, peer, maxsize=EVENT_QUEUE):
        """Attach an event stream. Owner only -- events name the customer site.

        The stream carries device names, VPN endpoints, LAN subnets and raw
        openvpn output, which is what do_logs refuses a non-owner and what
        do_status withholds.

        The check and the attach are one critical section on purpose: checking
        under one acquisition and appending under another lets a session end in
        between, and the subscription then belongs to a session nobody
        authorized it against.
        """
        sub = Subscriber(maxsize)
        with self._lock:
            self._require_owner(peer)
            self._subscribers.append(sub)
            self._last_activity = self._clock()
        return sub

    def remove_subscriber(self, sub):
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    def _on_event(self, event):
        with self._lock:
            secrets, subscribers = list(self._secrets), list(self._subscribers)
        payload = rpc.scrub(_event_frame(event), secrets)
        for sub in subscribers:
            sub.put(payload)

    # -- dispatch

    def call(self, method, params, peer):
        handler = getattr(self, "do_" + method, None) if method in METHODS else None
        if handler is None:
            # Named "UnknownMethod", not left as the bare default "Error",
            # specifically so ServiceBackend._call can tell "this daemon is
            # simply behind" apart from every other refusal and rewrite the
            # message into something that names the actual cause -- see its
            # own comment at that rewrite for why that has to happen on the
            # client, not here: this daemon has no way to know whether
            # `method` is one a newer client legitimately expects, or a typo.
            message = "unknown method %r" % method
            raise Talk2MError(message, fault=Fault(None, "UnknownMethod", message, "", ""))
        with self._lock:
            owner = self._owner
        # The reaper is asking "is the owner still there"; a stranger polling
        # the socket is not evidence that they are, so only the owner (or
        # anyone at all, while the session is unclaimed) can postpone it.
        if owner is None or peer.uid == owner.uid:
            self._last_activity = self._clock()
        return handler(params, peer)

    def _require_owner(self, peer):
        with self._lock:
            owner = self._owner
            if owner is None:
                raise Talk2MError(
                    "not logged in",
                    fault=Fault(None, "NotLoggedIn", "not logged in",
                                "run `catchfree list` first, which logs the service in", ""))
            if peer.uid != owner.uid:
                raise Talk2MError(
                    "uid %d holds this session (pid %d)" % (owner.uid, owner.pid),
                    fault=Fault(None, "SessionHeld",
                                "uid %d holds this session (pid %d)" % (owner.uid, owner.pid),
                                "Talk2M allows one device per user, so a second person cannot "
                                "take it over. Ask them to disconnect, or use another Talk2M user.",
                                ""))
            if self._backend is None:
                # An owner set with no backend behind it is a torn-down session --
                # _owner and _backend are cleared under two separate acquisitions
                # of this lock in places like shutdown(), so a caller can land here
                # in the gap between them. Leaving _owner set would lock every other
                # uid out (and reap_if_idle() returns early when backend is None
                # too, so it would never heal on its own); clear it here instead.
                # Same reasoning as do_logout and reap_if_idle: a subscription or a
                # secret authorized against this dead session must not survive into
                # the next owner's, so all three go together here too.
                self._owner = None
                self._secrets = []
                self._subscribers = []
                raise Talk2MError(
                    "not logged in",
                    fault=Fault(None, "NotLoggedIn", "not logged in",
                                "run `catchfree list` first, which logs the service in", ""))
            return self._backend

    def _forget(self, password):
        """Drop one password from the scrub list, if it is still there.

        Caller must hold self._lock.
        """
        if password in self._secrets:
            self._secrets.remove(password)

    # -- methods

    def do_hello(self, params, peer):
        with self._lock:
            owner = self._owner
            backend = self._backend
        return {
            "version": __version__,
            "methods": list(METHODS),
            # The digest of the package THIS process imported, which is the
            # only thing here that can tell a client "you edited catchfree and
            # did not deploy it" -- version and methods are both identical
            # across exactly those edits. Read at import, not now: see
            # service._fingerprint_package() for why a re-read would report
            # the new files from a daemon still running the old ones.
            "build": PACKAGE_BUILD,
            "owner": owner.uid if owner else None,
            "state": (backend.status() if backend else idle_status())["state"],
        }

    def do_login(self, params, peer):
        account = params.get("account")
        user = params.get("user")
        password = params.get("password")
        if not (account and user and password):
            raise Talk2MError("login needs account, user and password")
        with self._lock:
            if self._owner is not None and self._owner.uid != peer.uid:
                self._require_owner(peer)
            if self._authenticating:
                raise Talk2MError(
                    "another login is already in progress",
                    fault=Fault(None, "LoginInProgress",
                                "another login is already in progress",
                                "someone else is logging in right now; try again in "
                                "a moment", ""))
            self._authenticating = True
            self._secrets.append(password)
        try:
            try:
                with self._lock:
                    if self._backend is None:
                        self._backend = self._new_backend()
                        self._backend.subscribe(self._on_event)
                    backend = self._backend
                result = backend.login(account, user, password,
                                       sms_code=params.get("smsCode"),
                                       send_sms=bool(params.get("sendSms")))
            except Exception:
                with self._lock:
                    self._forget(password)
                raise
            with self._lock:
                if result.status == "ok":
                    # The password is already in _secrets from the start of this
                    # attempt; leave it there for do_logout to clear later. Each
                    # attempt only ever adds and removes its own password, so a
                    # concurrent attempt's entry (e.g. one still mid two-step) is
                    # never touched here.
                    self._owner = peer
                elif result.status != "two_step_required":
                    # Not reachable today -- LoginResult only ever returns "ok"
                    # or "two_step_required" -- kept so a future failure status
                    # can't strand a password in the scrub list forever.
                    self._forget(password)
                # "two_step_required" is neither success nor failure: nobody
                # owns the session yet, and the password stays in _secrets
                # because the client will resend this same password with an
                # smsCode on retry. Forgetting it here would leave that retry's
                # window unscrubbed for no reason.
        finally:
            with self._lock:
                self._authenticating = False
        return {"status": result.status, "fleet": result.fleet,
                "twoStep": result.two_step, "userId": result.user_id}

    def do_fleet(self, params, peer):
        return self._require_owner(peer).fleet()

    def do_connect(self, params, peer):
        backend = self._require_owner(peer)
        device = params.get("device")
        if device is None:
            raise Talk2MError("connect needs a device")
        return backend.connect(device)

    def do_disconnect(self, params, peer):
        self._require_owner(peer).disconnect()
        return {"state": State.IDLE}

    def do_status(self, params, peer):
        with self._lock:
            backend, owner = self._backend, self._owner
        status = backend.status() if backend else idle_status()
        if owner is not None and peer.uid != owner.uid:
            # A non-owner learns that a tunnel exists, not which customer site it
            # reaches; hello() tells them whose it is. Same nine keys either way --
            # every backend reports one status shape and front-ends rely on it.
            return dict(idle_status(), state=status["state"])
        return status

    def do_stats(self, params, peer):
        # Owner-only, like do_logs and do_fleet -- statistics describe the
        # tunnel this session holds, not something a stranger polling the
        # socket is entitled to see. Unlike do_status, there is no redacted
        # answer for a non-owner: withholding the numbers means refusing the
        # call, not handing back a same-shaped dict of Nones.
        # backend.stats() itself already degrades to stats.idle_stats() when
        # the owner is logged in but no tunnel is up, so nothing extra is
        # needed here for that case -- only _require_owner's usual failure
        # (no owner yet, or a stale owner with no backend behind it) raises.
        backend = self._require_owner(peer)
        return backend.stats()

    def do_logs(self, params, peer):
        backend = self._require_owner(peer)
        limit = int(params.get("limit", 200))
        with self._lock:
            secrets = list(self._secrets)
        return [rpc.scrub(_event_frame(e), secrets) for e in backend.logs(limit)]

    def do_device_log(self, params, peer):
        # Owner-only, exactly like do_logs and do_stats: a device's logbook names
        # the customer site, who was there and what they did to it, which is the
        # same class of thing do_status already withholds from a stranger.
        backend = self._require_owner(peer)
        device = params.get("device")
        if device is None:
            raise Talk2MError("device_log needs a device")
        return backend.device_log(device, limit=params.get("limit", DEVICE_LOG_LINES))

    def do_add_device_log(self, params, peer):
        """The one write this daemon makes. Owner-only, and never on its own.

        Nothing in this process ever calls it: it happens because a client asked,
        which happens because a person typed a note and confirmed it. There is no
        automatic "session ended" line, no default text, and no retry -- Talk2M
        offers no way to delete or edit a line once it is written.

        The message is validated by the backend (backend.log_message), which
        refuses whitespace and anything that is not text; `categories` is checked
        here instead, because a JSON string is iterable and would otherwise be
        silently spread into one category per character on its way through.
        """
        backend = self._require_owner(peer)
        device = params.get("device")
        if device is None:
            raise Talk2MError("add_device_log needs a device")
        categories = params.get("categories")
        if categories is None:
            categories = []
        if not isinstance(categories, list):
            raise Talk2MError("add_device_log categories must be a list")
        return backend.add_device_log(device, params.get("message"),
                                      categories=categories)

    def do_log_categories(self, params, peer):
        return self._require_owner(peer).log_categories()

    def do_dump(self, params, peer):
        backend = self._require_owner(peer)
        return backend.dump(full=bool(params.get("full")),
                            include_config=bool(params.get("includeConfig")),
                            language=params.get("language", "en"))

    def do_logout(self, params, peer):
        backend = self._require_owner(peer)
        backend.logout()
        with self._lock:
            self._owner = None
            self._secrets = []
            # A subscription is authorized against one session (subscribe()
            # checks ownership once, at attach time), so it must not survive
            # this session ending -- otherwise a former owner who keeps the
            # connection open would go on receiving the next owner's stream.
            self._subscribers = []
            # And the backend itself must not survive either: its _log deque
            # holds up to LOG_LIMIT events from this session -- device names,
            # VPN endpoints, LAN subnets -- and the next owner's logs() would
            # otherwise return them, re-scrubbed against the wrong secrets.
            self._backend = None
        return {"state": State.IDLE}

    # -- shutdown

    def shutdown(self):
        """Log the session out, if a backend has ever been created, then forget it.

        Called both from the SIGTERM handler and from main()'s `finally`, so it
        has to be safe to run twice, and it must never raise -- an exception
        here must not stop the process from exiting, which is the one thing
        that matters more than a clean Talk2M logout at this point. Like every
        other entry point, the lock is not held across the backend call:
        backend.logout() disconnects the device and closes the user tunnel,
        which can take a while.
        """
        with self._lock:
            backend, self._backend = self._backend, None
        if backend is None:
            return
        try:
            backend.logout()
        except Exception as exc:
            print("warning: shutdown: logout failed: %s" % exc, file=sys.stderr)
        with self._lock:
            self._owner = None
            self._secrets = []
            self._subscribers = []

    # -- idle reaper

    def reap_if_idle(self):
        """Log out an idle session.

        Three things stop the reaper, per the design: a live tunnel, a client that
        is still subscribed, and recent activity. A tunnel that someone is watching
        is not idle no matter how quiet the socket is.
        """
        with self._lock:
            backend, owner, watchers = self._backend, self._owner, len(self._subscribers)
        # This is a fast path, not a guarantee: the lock is released below,
        # across backend.status() and backend.logout(), and self._owner stays
        # set throughout that window, so the current owner can legitimately
        # call subscribe() (atomic since Fix in subscribe()) in the middle of
        # their own session being reaped. That subscriber is appended after
        # this snapshot and would survive teardown to receive the next
        # owner's events, which is why the teardown below clears them too.
        if backend is None or owner is None or watchers:
            return False
        if backend.status()["state"] != State.IDLE:
            return False
        if self._clock() - self._last_activity < self._idle_timeout:
            return False
        backend.logout()
        with self._lock:
            self._owner = None
            self._secrets = []
            # A subscription attached while the lock was released above (see
            # the comment at the top of this method) is authorized against
            # the session that just ended, not the next one, so it must not
            # survive -- otherwise it would go on receiving the next owner's
            # device names, VPN endpoints and LAN subnets.
            self._subscribers = []
            # Same reasoning as do_logout: the backend's own event log must not
            # survive into the next owner's session either.
            self._backend = None
        return True


def sd_notify(message):
    """Tell systemd we are ready. Ten lines instead of a dependency.

    Type=notify means systemd holds dependent units until the socket is actually
    listening, rather than racing them against a fork.
    """
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return False
    if address.startswith("@"):          # abstract namespace
        address = "\0" + address[1:]
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC)
        sock.connect(address)
        sock.sendall(message.encode("utf-8"))
        sock.close()
    except OSError:
        return False
    # systemd's own guidance: unset it once used, so it is not inherited by
    # every openvpn and ip child process this daemon goes on to spawn.
    os.environ.pop("NOTIFY_SOCKET", None)
    return True


def peer_credentials(sock):
    """(pid, uid, gid) of whoever is on the other end.

    SO_PEERCRED is the kernel's answer, not the client's claim, so it cannot be
    forged. Group membership on the socket is the authorization boundary; this is
    for telling the owner apart from everyone else, and for saying so in refusals.
    """
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return Peer(*struct.unpack("3i", raw))


class Handler(socketserver.StreamRequestHandler):
    """One connection: requests in on this thread, events out on another."""

    def handle(self):
        self._write_lock = threading.Lock()
        self._subscriber = None
        self._closing = False
        peer = peer_credentials(self.connection)
        service = self.server.service
        pump = None
        try:
            while True:
                # Bounded read: rpc.decode checks the cap, but only once the line
                # is already in memory. An unprivileged client sending an endless
                # line with no newline would make this root process buffer without
                # limit before that check ever ran.
                line = self.rfile.readline(rpc.MAX_LINE + 1)
                if not line:
                    break
                if len(line) > rpc.MAX_LINE:
                    self._send(rpc.fail(None, "BadFrame", "frame too large",
                                        "frames are one JSON object per line"))
                    break
                if not line.strip():
                    continue
                try:
                    request_id, method, params = rpc.decode_request(line)
                except rpc.FrameError as exc:
                    self._send(rpc.fail(None, "BadFrame", str(exc),
                                        "frames are one JSON object per line"))
                    continue
                if method == "subscribe":
                    try:
                        fresh = service.subscribe(peer)
                    except Talk2MError as exc:
                        fault = exc.fault
                        self._send(rpc.fail(request_id,
                                            fault.name if fault else "Error",
                                            str(exc),
                                            fault.hint if fault else ""))
                    except Exception as exc:  # never take the daemon down for one client
                        self._send(rpc.fail(request_id, "InternalError", str(exc), ""))
                    else:
                        # A subscription is authorized against one session; a
                        # client that was detached (its session ended) must be
                        # able to attach a fresh one rather than being stuck
                        # with a permanently empty subscriber slot.
                        stale, self._subscriber = self._subscriber, fresh
                        if stale is not None:
                            service.remove_subscriber(stale)
                        if pump is None:
                            pump = threading.Thread(target=self._pump,
                                                    name="catchfree-events", daemon=True)
                            pump.start()
                        self._send(rpc.ok(request_id, {"subscribed": True}))
                    continue
                try:
                    result = service.call(method, params, peer)
                except Talk2MError as exc:
                    fault = exc.fault
                    self._send(rpc.fail(request_id,
                                        fault.name if fault else "Error",
                                        str(exc),
                                        fault.hint if fault else ""))
                except Exception as exc:      # never take the daemon down for one client
                    self._send(rpc.fail(request_id, "InternalError", str(exc), ""))
                else:
                    self._send(rpc.ok(request_id, result))
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._closing = True
            if self._subscriber is not None:
                service.remove_subscriber(self._subscriber)

    def _send(self, frame):
        # Nothing leaves the daemon without passing through scrub -- do_dump is
        # the one method carrying the certificate structure, and this is the
        # only place its "PRIVATE KEY" backstop is guaranteed to run. Events are
        # scrubbed a second time here; harmless, and _on_event still needs its
        # own pass to protect in-process subscribers.
        #
        # scrub() itself can now raise TypeError/ValueError: a value that is
        # neither JSON-native nor stringifiable fails inside scrub's own attempt
        # to convert it the way the encoder would (see rpc.scrub), so it has to
        # share encode()'s except below rather than run ahead of it unguarded --
        # otherwise that exception would escape _send entirely and take the
        # connection down instead of answering with InternalError.
        try:
            line = rpc.encode(rpc.scrub(frame, self.server.service.secrets()))
        except (TypeError, ValueError) as exc:
            # Always answer. A client blocked on an id we never reply to is
            # worse to diagnose than an error frame.
            line = rpc.encode(rpc.fail(frame.get("id"), "InternalError",
                                       "could not encode the response: %s" % exc, ""))
        with self._write_lock:
            try:
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
            except (OSError, ValueError):
                pass

    def _pump(self):
        # Reads self._subscriber fresh each iteration rather than closing over
        # one instance, so it follows whatever the connection is currently
        # subscribed to (including "nothing", after a logout detaches it) and
        # picks up a replacement transparently if the client re-subscribes.
        while not self._closing:
            subscriber = self._subscriber
            if subscriber is None:
                time.sleep(0.2)
                continue
            payload = subscriber.get(timeout=0.2)
            if payload is not None:
                self._send(rpc.event(payload))


class DaemonServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, socket_path, service):
        self.service = service
        super().__init__(socket_path, Handler)


def serve(socket_path, service, group=None, mode=0o660):
    """Bind the socket and return the server, not yet serving.

    A stale socket from a crashed daemon would make bind fail, so it is removed
    first -- systemd's RuntimeDirectory normally does this for us, but not when the
    daemon is run by hand.
    """
    try:
        os.unlink(socket_path)
    except FileNotFoundError:
        pass
    previous_umask = os.umask(0o177)
    try:
        server = DaemonServer(socket_path, service)
    finally:
        os.umask(previous_umask)
    if group:
        import grp
        try:
            os.chown(socket_path, -1, grp.getgrnam(group).gr_gid)
        except (KeyError, PermissionError) as exc:
            print("warning: could not set group %s on %s: %s" % (group, socket_path, exc),
                  file=sys.stderr)
    os.chmod(socket_path, mode)
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(prog="catchfreed",
                                     description="catchfree privileged service")
    parser.add_argument("--socket", default=os.environ.get("CATCHFREE_SOCKET", DEFAULT_SOCKET))
    parser.add_argument("--group", default=os.environ.get("CATCHFREE_GROUP", "catchfree"),
                        help="group allowed to use the socket")
    parser.add_argument("--server", default=os.environ.get("CATCHFREE_SERVER"),
                        help="Talk2M account server override")
    parser.add_argument("--idle-timeout", type=int, default=IDLE_TIMEOUT)
    args = parser.parse_args(argv)

    service = Service(backend_factory=lambda: DirectBackend(args.server),
                      idle_timeout=args.idle_timeout)
    server = serve(args.socket, service, group=args.group)
    sd_notify("READY=1")
    reaper = threading.Thread(target=_reap_forever, args=(service,), daemon=True)
    reaper.start()

    def _handle_sigterm(signum, frame):
        # Python's default disposition for SIGTERM is to die immediately, which
        # would skip the `finally` below entirely -- no route cleanup, no
        # disconnectDevice, no closeUserTunnel, and Talk2M going on believing
        # the device is still connected. Tear the session down here instead.
        #
        # server.shutdown() must run on a thread other than the one blocked in
        # serve_forever() or it deadlocks (this handler runs on that thread,
        # interrupting it), so hand it to a throwaway thread rather than
        # calling it directly.
        service.shutdown()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    print("catchfreed listening on %s" % args.socket, file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.shutdown()
        server.shutdown()
        server.server_close()
    return 0


def _reap_forever(service, interval=60):
    while True:
        time.sleep(interval)
        try:
            service.reap_if_idle()
        except Exception as exc:
            print("warning: idle reaper: %s" % exc, file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())

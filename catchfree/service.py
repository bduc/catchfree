"""ServiceBackend: the Backend interface, spoken over the daemon's socket.

The CLI and the GUI cannot tell this apart from DirectBackend, which is the point
of the seam. One socket carries both request/response and the event stream, so a
reader thread demultiplexes: frames with an id belong to a waiting caller, frames
with an event belong to the subscribers.

This module is also the shared home of the wire protocol's method list
(METHODS) and of everything that compares a live daemon against what this
build of catchfree expects (ServiceSkew, check_skew, describe_skew). Not
daemon.py: daemon.py already imports DEFAULT_SOCKET from here, so this is the
side of the import that can be shared without a cycle, and "what does a
client of this socket expect" is a property of the client end of the seam,
which is exactly what this file is.
"""

import hashlib
import itertools
import os
import socket
import sys
import threading
from typing import NamedTuple, Tuple

from . import __version__, rpc
from .backend import (Backend, DEVICE_LOG_LINES, LoginResult, fleet_rows,
                      log_categories_of, log_message, nothing_written)
from .errors import Fault, Talk2MError
from .session import Event

DEFAULT_SOCKET = "/run/catchfree/sock"

# The methods this build of catchfree knows how to call. daemon.py imports
# this same tuple for do_hello's "methods" list and for call()'s dispatch
# gate, so under one checkout, client and daemon always agree trivially --
# they only disagree when the checkout has moved and the running daemon
# binary has not, which is exactly the skew check_skew() exists to catch (see
# CLAUDE.md's "updating the checkout does not update the daemon").
METHODS = ("hello", "login", "fleet", "connect", "disconnect",
           "status", "stats", "logs", "device_log", "add_device_log",
           "log_categories", "dump", "logout")

# The fix, spelled out once. Reused verbatim by describe_skew() (the
# unmissable-but-non-blocking warning) and by _call()'s rewrite of an
# UnknownMethod refusal (the error a command actually gets when it reaches
# for something this old) -- both are the same underlying cause, so both
# hand the person the same command.
#
# The `rm -rf` first is not tidiness, and leaving it out was a real bug in
# this string: `cp -r` only ever ADDS. A module deleted from the checkout
# stays behind in the installed tree forever, and a stale one there is worse
# than a missing one because it still imports -- renaming catchfree/gui to
# catchfree/web left exactly that behind. So the command that tells someone
# how to fix a stale daemon has to not leave a differently-stale one. It is
# safe while catchfreed is running: the process holds its files by inode, not
# by path, and the same command line restarts it immediately after.
REINSTALL_COMMAND = ("sudo rm -rf /usr/lib/catchfree/catchfree"
                     " && sudo cp -r catchfree /usr/lib/catchfree/"
                     " && sudo systemctl restart catchfreed")
REINSTALL_CAVEAT = "restarting drops any tunnel it is currently holding"

# The other direction's fix. A daemon NEWER than this client is not something
# reinstalling from this checkout would repair -- that would downgrade the
# service to match the older client, which is backwards and drops a tunnel to
# do it. The client is the one to move.
UPDATE_CLIENT_HINT = ("update this checkout instead -- reinstalling the service from here "
                      "would downgrade it")


def _fingerprint_package(root=None):
    """A short digest of this package's own source, as it was at import.

    `root` defaults to this package's own directory, which is the only value
    the shipped code ever passes. It is a parameter so the rules below --
    what counts, what is skipped, what an unreadable tree answers -- can be
    tested against a scratch tree instead of against catchfree itself, which
    cannot be edited from a test.

    __version__ is a hand-maintained string. It answers "which release is
    this", and it is the wrong instrument for "is the daemon running the same
    code as me", because the overwhelmingly common case in this project is two
    builds that are genuinely different and both call themselves 0.2.0 --
    every edit between version bumps. Nothing about METHODS or the fleet-row
    schema has to change for a behaviour fix to matter, so the pre-existing
    checks were silent for exactly the changes most often deployed.

    Read at import and never again, deliberately. This must describe the code
    the process actually LOADED, not the files on disk right now, and those
    two part company at the moment that matters most: `mise run deploy`
    without a restart leaves a running daemon executing the old modules while
    the new ones sit on disk beside it. Re-reading would report the new digest
    from a process still running the old code -- confidently wrong, and worse
    than saying nothing.

    Only .py files, because only those are what a daemon runs. The web UI's
    assets are served by whichever unprivileged process runs `catchfree web`,
    out of that process's own tree, so an installed copy having stale CSS says
    nothing about the daemon and should not be reported as if it did.

    A digest, not a timestamp: mtimes differ after any `cp -r` whether or not
    the bytes did, so they would cry stale on every deploy of identical code.
    Truncated because this is shown to people, and 48 bits is far past what
    telling two builds apart needs -- it is not a security boundary. Failure
    to read the tree at all answers "" rather than raising: an unreadable
    package is not a reason to stop the client from working, it just means
    this particular comparison cannot be made.
    """
    if root is None:
        root = os.path.dirname(os.path.abspath(__file__))
    if not os.path.isdir(root):
        return ""
    digest = hashlib.sha256()
    hashed = 0

    def _reraise(error):
        # os.walk swallows every OSError it hits by default, so an unreadable
        # subdirectory would silently contribute nothing and yield a digest
        # that looks perfectly valid while describing only part of the tree.
        # Better to fail the whole fingerprint and answer "cannot tell".
        raise error

    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_reraise):
            # Sorted, and pruned of __pycache__: the walk order is part of the
            # digest, and bytecode is derived from the sources already hashed.
            dirnames[:] = sorted(name for name in dirnames if name != "__pycache__")
            for name in sorted(filenames):
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                # The path goes in too, so that moving a file between modules
                # registers even when its bytes are untouched.
                digest.update(os.path.relpath(path, root).encode("utf-8", "replace"))
                digest.update(b"\0")
                with open(path, "rb") as handle:
                    digest.update(handle.read())
                digest.update(b"\0")
                hashed += 1
    except OSError:
        return ""
    # Hashing nothing at all must NOT answer the digest of the empty string.
    # os.walk over a directory that is missing, empty, or holds no sources
    # raises nothing and simply yields no files, so that path produced a
    # stable, entirely valid-looking fingerprint that could never match a real
    # one -- a permanent "different build" warning for a client that had in
    # fact learned nothing. "" is the honest answer, and build_differs already
    # reads it as "cannot tell".
    return digest.hexdigest()[:12] if hashed else ""


# Computed once, at import. daemon.py reports this in do_hello()'s "build" and
# check_skew() compares it against the importing client's own -- see
# _fingerprint_package() for why it is read exactly here and no later.
PACKAGE_BUILD = _fingerprint_package()


def _service_error(message, hint):
    return Talk2MError(message, fault=Fault(None, "ServiceUnavailable", message, hint, ""))


def service_probe(socket_path=DEFAULT_SOCKET):
    """Why service_available said what it said.

    "up": something answered. "denied": the socket exists and is listening,
    but connecting to it was refused -- the service is running fine, this
    user just is not (yet) in the group that grants access, typically
    because `usermod -aG catchfree` was run in this same login session and
    has not taken effect. "down": anything else -- no socket, nobody home,
    connection refused. service_available() collapses "denied" and "down"
    to the same False, which is right for picking a backend but wrong for
    telling a user what to do about it -- see main()'s auto root-check gate.
    """
    if not hasattr(socket, "AF_UNIX"):
        # Windows has no Unix socket to reach, and the daemon is Linux-only for
        # now (DaemonServer subclasses socketserver.ThreadingUnixStreamServer,
        # POSIX-only too) -- there is nothing to probe, so report "nobody home"
        # instead of raising AttributeError out of what every command calls.
        return "down"
    try:
        # A context manager, so a failed connect() still closes the socket
        # instead of leaking the fd.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect(socket_path)
        return "up"
    except PermissionError:
        return "denied"
    except OSError:
        return "down"


def service_available(socket_path=DEFAULT_SOCKET):
    """True when something is listening and willing to talk to us."""
    return service_probe(socket_path) == "up"


# -- version/capability skew ------------------------------------------------
#
# The daemon runs from an installed copy (/usr/lib/catchfree/), a client from
# a checkout or a package that can move independently of it. Reinstalling the
# daemon's copy and restarting catchfreed is a step nothing enforces, so a
# client can easily be newer than the service it is talking to -- and until
# now that showed up as something that looked like a different bug every
# time: a "stats" method the daemon has never heard of, a fleet row missing
# `lastSeen` because the daemon's own fleet_rows() predates that field.
# Both are really one fact -- the daemon is behind -- so it is worth naming
# once, here, rather than rediscovering it as a fresh mystery each time a
# field or a method is added.


def _version_key(text):
    """`"0.10.2"` -> `(0, 10, 2)`, or None when it is not that shape.

    None means "not comparable", which is a real answer and not a failure:
    a version can be a git describe, a date, or anything else a packager
    chose, and guessing an order for two strings that do not share a shape is
    how you end up confidently telling someone the wrong direction.
    """
    if not isinstance(text, str):
        return None
    parts = text.strip().split(".")
    if not parts or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def compare_versions(daemon_version, client_version):
    """"older" / "newer" / "same" / "unknown", from the DAEMON's point of view."""
    if daemon_version == client_version:
        return "same"
    daemon_key, client_key = _version_key(daemon_version), _version_key(client_version)
    if daemon_key is None or client_key is None:
        return "unknown"
    return "older" if daemon_key < client_key else "newer"


class ServiceSkew(NamedTuple):
    """What a daemon (from its own hello()) offers, next to what this client expects.

    `missing_methods` are names in METHODS the daemon's own hello() did not
    list -- a total loss, the call cannot be made at all. `missing_fleet_keys`
    are keys this client's own fleet_rows() would have produced that a fleet
    the daemon actually returned did not carry -- a narrower loss, one field
    on an otherwise-working call. `missing` is the two run together, in that
    order, because that is the order the warning lists them in: a method
    gone entirely reads first, a thinner row second.

    `daemon_build`/`client_build` are _fingerprint_package() digests. They
    catch what the other two cannot: two builds that differ in behaviour
    while agreeing on every method, every fleet key and the version string --
    which is what every edit between version bumps looks like. Empty means
    the daemon did not report one (it predates the field), which is "cannot
    tell", not "the same".
    """
    client_version: str
    daemon_version: str
    missing_methods: Tuple[str, ...]
    missing_fleet_keys: Tuple[str, ...]
    daemon_build: str = ""
    client_build: str = ""

    @property
    def missing(self):
        return self.missing_methods + self.missing_fleet_keys

    @property
    def build_differs(self):
        """Whether both ends reported a build fingerprint and they disagree.

        Both halves have to be present. An empty daemon_build is a daemon too
        old to send one, and an empty client_build is a package this process
        could not read; neither is evidence of anything, and reading either as
        "differs" would fire this warning permanently against exactly the old
        daemons the rest of the check already describes better.
        """
        return bool(self.daemon_build) and bool(self.client_build) \
            and self.daemon_build != self.client_build

    @property
    def relation(self):
        """Where the daemon sits relative to this client: the one place direction is decided.

        Ordered by how much the evidence actually supports:

        - a missing method or fleet key is proof of "older". A newer daemon
          does not lose the methods an older client asks for, so this outranks
          any version string, including one that claims otherwise.
        - failing that, the version strings, when both parse as dotted
          numbers. This is the arm that used to be missing: `stale` was true
          on ANY difference but the wording said "older" unconditionally, so a
          NEWER daemon was announced as older, with a fix that would have
          downgraded it.
        - failing that, "different": same version or unorderable ones, but a
          build fingerprint that disagrees, or version strings that differ
          without a shape to compare. Direction genuinely unknown, and saying
          so is better than picking one.
        """
        if self.missing:
            return "older"
        order = compare_versions(self.daemon_version, self.client_version)
        if order in ("older", "newer"):
            return order
        if order == "unknown" or self.build_differs:
            return "different"
        return "same"

    @property
    def stale(self):
        """Whether there is anything here worth telling a person about.

        Anything but "same". A bare version difference counts with no missing
        method behind it -- two builds can disagree on `__version__` before any
        method or fleet-row shape has diverged -- and so does a bare build
        difference with the version strings agreeing, which is the ordinary
        shape of an un-deployed edit.
        """
        return self.relation != "same"


def _expected_fleet_keys():
    """The keys THIS build's own fleet_rows() produces, in schema order.

    Derived by actually calling fleet_rows() against a synthetic, one-device
    StartupInfo rather than hard-coded as a literal list of names: a literal
    here would itself be exactly the kind of copy that drifts from the real
    schema the way the daemon's installed copy already has -- see this
    module's own docstring. Calling the real function instead means this
    check can never itself go stale.
    """
    sample = fleet_rows({"deviceInfos": [{"id": 0, "name": ""}],
                         "DeviceConnectionInfos": []})
    return list(sample[0])


def fleet_key_skew(rows):
    """Which of this client's expected fleet-row keys `rows` is missing.

    Every row from one fleet() call is built by the same fleet_rows() call
    inside the daemon, so the first row alone answers this for the whole
    list -- if it is missing a key, they all are. An empty fleet answers
    nothing either way (there is no row to look at), so that returns ()
    rather than guessing; it is not evidence the daemon is fine, only that
    this call cannot tell.
    """
    if not rows:
        return ()
    present = rows[0]
    return tuple(key for key in _expected_fleet_keys() if key not in present)


def check_skew(hello, rows=None, client_methods=METHODS):
    """A ServiceSkew from one hello() reply, and optionally one fleet() reply.

    `hello` is whatever ServiceBackend.hello() returned -- the daemon's own
    "version"/"methods", nothing this client has to trust blindly, since
    do_hello answers from the daemon's own METHODS and __version__. `rows`
    is a fleet already fetched by the caller, when there is one; passed
    through to fleet_key_skew() unchanged. Passing None (the default) means
    "no fleet to check", not "the fleet was empty" -- see fleet_key_skew()'s
    own docstring for why those two have to stay distinct.
    """
    daemon_methods = set(hello.get("methods") or ())
    missing_methods = tuple(name for name in client_methods if name not in daemon_methods)
    return ServiceSkew(
        client_version=__version__,
        daemon_version=hello.get("version") or "unknown",
        missing_methods=missing_methods,
        missing_fleet_keys=fleet_key_skew(rows) if rows is not None else (),
        # "" for a daemon that predates the field -- build_differs treats that
        # as "cannot tell", which is what it is.
        daemon_build=hello.get("build") or "",
        client_build=PACKAGE_BUILD,
    )


def describe_skew(skew):
    """The one sentence a person should see for `skew`, or None when it is current.

    Shared by the CLI (printed to stderr, see cli.py's warn_stale_service)
    and the GUI (folded into Bridge.snapshot(), see bridge.py) so both
    say the same thing about the same daemon -- neither front end invents
    its own wording for what is, underneath, the same fact.
    """
    if not skew.stale:
        return None
    missing = skew.missing
    relation = skew.relation

    # A newer daemon is the one case where the fix is not "reinstall the
    # service": doing that from an older checkout would downgrade it, and drop
    # a tunnel on the way. Say so instead of handing over a command that makes
    # things worse.
    if relation == "newer":
        return (
            "warning: the catchfree service (%s) is NEWER than this client (%s).\n"
            "         %s" % (skew.daemon_version, skew.client_version, UPDATE_CLIENT_HINT)
        )

    if missing:
        headline = ("the catchfree service is older than this client and does not\n"
                    "         support: %s." % ", ".join(missing))
    elif relation == "older":
        headline = ("the catchfree service (%s) is older than this client (%s)."
                    % (skew.daemon_version, skew.client_version))
    elif skew.build_differs:
        # Same version string, different bytes: an edit that has not been
        # deployed, which is the ordinary case here and the one no other check
        # can see. Which side is ahead is genuinely unknown -- the digest is a
        # digest, it has no order -- so this does not guess, it just says they
        # are not the same code and names the usual cause.
        headline = ("the catchfree service is running a different build of catchfree\n"
                    "         than this client (both call themselves %s -- an edit that has not\n"
                    "         been deployed looks exactly like this)." % skew.client_version)
    else:
        headline = ("the catchfree service (%s) and this client (%s) are different versions."
                    % (skew.daemon_version, skew.client_version))
    return (
        "warning: %s Reinstall and restart it:\n"
        "           %s\n"
        "         (%s)" % (headline, REINSTALL_COMMAND, REINSTALL_CAVEAT)
    )


class _Slot:
    """One in-flight request, waiting for its answer."""

    def __init__(self):
        self.ready = threading.Event()
        self.frame = None

    def set(self, frame):
        self.frame = frame
        self.ready.set()

    def wait(self, timeout):
        return self.frame if self.ready.wait(timeout) else None


class ServiceBackend(Backend):
    owns_tunnel = False  # the daemon holds it and outlives us

    def __init__(self, socket_path=DEFAULT_SOCKET, timeout=90.0):
        self._path = socket_path
        self._timeout = timeout
        self._sock = None
        self._rfile = None
        self._wfile = None
        # One reentrant lock covers both writes and connection lifecycle
        # (connect and disconnect). Two locks -- one for writes, one for
        # lifecycle -- would need a documented acquisition order between them,
        # and someone would eventually get it backwards; a single lock has no
        # ordering to get wrong.
        self._lock = threading.RLock()
        self._ids = itertools.count(1)
        self._pending = {}
        self._subscribers = []
        self._arrived = threading.Semaphore(0)
        self._resubscribe = False
        self._had_connection = False
        self._reader_error = None

    # -- connection

    def _ensure(self):
        """Build a connection if there isn't one already.

        Guarded start to finish by `_lock`: the "is there one?" check and the
        connect that follows it must be one atomic step, or two threads
        racing in here can each decide there is no connection and each build
        one, orphaning whichever socket and reader thread loses.
        """
        with self._lock:
            if self._sock is not None:
                return
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.connect(self._path)
            except FileNotFoundError:
                sock.close()
                raise _service_error(
                    "the catchfree service is not running",
                    "start it with `sudo systemctl start catchfreed`, or use "
                    "`--backend direct` (which needs root)") from None
            except PermissionError:
                sock.close()
                raise _service_error(
                    "not allowed to talk to the catchfree service",
                    "add yourself to the catchfree group: `sudo usermod -aG catchfree $USER`, "
                    "then log out and back in") from None
            except OSError as exc:
                sock.close()
                raise _service_error("cannot reach the catchfree service: %s" % exc,
                                     "check that catchfreed is running") from None
            self._sock = sock
            self._rfile = sock.makefile("r", encoding="utf-8", newline="\n")
            self._wfile = sock.makefile("w", encoding="utf-8", newline="\n")
            self._reader_error = None
            # A reconnection has no subscription on the daemon even though this
            # object still holds the callbacks, so the next _call must re-attach
            # the stream -- otherwise a front-end that subscribed keeps its
            # callbacks and silently stops receiving anything. Only a rebuild
            # needs this: subscribe() appends its callback before calling
            # _ensure(), so the very first connection would otherwise also set
            # this and cost the next _call() a pointless extra subscribe RPC.
            if self._had_connection and self._subscribers:
                self._resubscribe = True
            self._had_connection = True
            # Passed in rather than read back off self._rfile inside the thread:
            # a close() racing this reader between two loop iterations (i.e. not
            # blocked inside readline() at the moment of shutdown) must not have
            # it pick up whatever self._rfile has become by then -- None, or a
            # later reconnection's file. Binding it once here ties this thread to
            # the one file object it was actually built to read.
            threading.Thread(target=self._read_forever, args=(self._rfile,),
                             name="catchfree-rpc", daemon=True).start()

    def _drop_connection(self):
        """Tear down a dead connection so the next _ensure() rebuilds one.

        Guarded start to finish by `_lock`, the same lock `_ensure()` takes,
        so a teardown here and a rebuild there can never interleave. The
        handles are snapshotted into locals before the attributes are
        cleared, and everything below closes those locals, not `self._sock`
        et al. -- so this always tears down the connection this call was
        asked to tear down, never one another thread has since built.

        Shutdown before close: the reader thread is almost always blocked in a
        read on _rfile, and closing that buffered object out from under it
        would block this call until the read unblocks on its own -- which
        without traffic is never. Shutdown operates on the socket itself, so
        it reliably makes that blocked read return end-of-file instead. Every
        step here tolerates the connection already being half (or fully) dead.
        """
        with self._lock:
            sock, rfile, wfile = self._sock, self._rfile, self._wfile
            self._sock = None
            self._rfile = None
            self._wfile = None
            try:
                sock and sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            for handle in (rfile, wfile):
                try:
                    handle and handle.close()
                except (OSError, ValueError):
                    pass
            try:
                sock and sock.close()
            except OSError:
                pass

    def _read_forever(self, rfile):
        try:
            while True:
                # This is the response side of the socket -- a `dump` reply needs
                # the larger of the two caps, not the one that bounds what a
                # client may send the daemon.
                line = rfile.readline(rpc.MAX_FRAME + 1)
                if not line:
                    break
                if len(line) > rpc.MAX_FRAME:
                    self._reader_error = "the service sent a frame larger than the protocol allows"
                    break
                try:
                    frame = rpc.decode(line, limit=rpc.MAX_FRAME)
                except rpc.FrameError:
                    continue
                if "event" in frame:
                    self._dispatch_event(frame["event"])
                else:
                    slot = self._pending.pop(frame.get("id"), None)
                    if slot is not None:
                        slot.set(frame)
        except (OSError, ValueError):
            pass
        finally:
            for slot in list(self._pending.values()):
                slot.set(None)

    def _dispatch_event(self, payload):
        event = Event(payload.get("step", ""), payload.get("status", ""),
                      payload.get("message", ""), payload.get("detail", ""))
        for callback in list(self._subscribers):
            try:
                callback(event)
            except Exception:
                pass          # a front-end that raises must not kill the reader
        self._arrived.release()

    def _call(self, method, params=None):
        self._ensure()
        if self._resubscribe and method != "subscribe":
            self._resubscribe = False
            try:
                self._call("subscribe")
            except Talk2MError as exc:
                # Not the owner yet is routine; connect() subscribes again.
                if not (exc.fault and exc.fault.name == "NotLoggedIn"):
                    raise
        request_id = next(self._ids)
        slot = _Slot()
        self._pending[request_id] = slot
        # The write and a failed write's teardown share one critical section.
        # _drop_connection() takes _lock itself; since it is reentrant, that
        # nested acquisition from inside this one is safe rather than a
        # deadlock. The wait below is deliberately outside this block: it can
        # take up to _timeout, and holding the lock across it would serialize
        # every concurrent request behind whichever one is slowest to answer.
        with self._lock:
            try:
                self._wfile.write(rpc.encode(rpc.request(request_id, method, params)))
                self._wfile.flush()
            except (OSError, ValueError) as exc:
                self._pending.pop(request_id, None)
                self._drop_connection()
                raise _service_error("lost the connection to the catchfree service: %s" % exc,
                                     "it may have restarted -- try again") from None
        frame = slot.wait(self._timeout)
        if frame is None:
            self._pending.pop(request_id, None)
            if self._reader_error:
                message = self._reader_error
                hint = ("that frame was too large for the protocol's line limit -- "
                        "this points at a version mismatch between the client and "
                        "catchfreed, not an unhealthy service")
            else:
                message = "the catchfree service did not answer"
                hint = "check `systemctl status catchfreed` and its journal"
            raise _service_error(message, hint)
        if not frame.get("ok"):
            error = frame.get("error") or {}
            code = error.get("code", "Error")
            message = error.get("message", "the service refused the request")
            hint = error.get("hint", "")
            # "unknown method 'stats' (code None)" is technically true and
            # useless: it names the symptom, not the cause. This is the one
            # place that failure can be told apart from an actual typo or a
            # client bug -- `method` here is one of METHODS, a name this
            # build of catchfree deliberately sent, so a daemon refusing to
            # recognise it is behind, not asked wrong. Rewritten here, at the
            # source, so the CLI and the GUI both inherit the fix without
            # either having to special-case a fault code of its own.
            if code == "UnknownMethod" and method in METHODS:
                message = "the catchfree service does not support %r yet" % method
                hint = "reinstall and restart it: %s (%s)" % (REINSTALL_COMMAND, REINSTALL_CAVEAT)
            raise Talk2MError(message, fault=Fault(None, code, message, hint, ""))
        return frame.get("result")

    def close(self):
        # _drop_connection() takes _lock itself now, so a concurrent in-flight
        # _call cannot have _wfile pulled out from under its write and turn
        # that into a raw "I/O operation on closed file".
        self._drop_connection()

    def wait_for_events(self, count, timeout=5.0):
        """Block until count events have arrived, or timeout. For tests and the CLI."""
        for _ in range(count):
            if not self._arrived.acquire(timeout=timeout):
                return False
        return True

    # -- Backend

    def hello(self):
        """The daemon's own self-description: version, methods, owner, state.

        Not part of the Backend interface -- DirectBackend and FakeBackend
        have no daemon to describe -- so this is a ServiceBackend-only extra,
        for check_skew() (see this module's own "version/capability skew"
        section) and anything else that wants to know what is actually
        listening on the other end. Needs no login: do_hello answers anyone
        in the catchfree group, same as service_probe -- see daemon.py's
        Service docstring.
        """
        return self._call("hello")

    def login(self, account, user, password, sms_code=None, send_sms=False):
        result = self._call("login", {"account": account, "user": user, "password": password,
                                      "smsCode": sms_code, "sendSms": bool(send_sms)})
        return LoginResult(result["status"], result.get("fleet") or [],
                           result.get("twoStep"), result.get("userId"))

    def fleet(self):
        return self._call("fleet")

    def connect(self, device_id):
        self._call("subscribe")
        return self._call("connect", {"device": device_id})

    def disconnect(self):
        self._call("disconnect")

    def status(self):
        return self._call("status")

    def stats(self):
        return self._call("stats")

    def logs(self, limit=200):
        return [Event(e.get("step", ""), e.get("status", ""),
                      e.get("message", ""), e.get("detail", ""))
                for e in self._call("logs", {"limit": limit})]

    def device_log(self, device_id, limit=DEVICE_LOG_LINES):
        return self._call("device_log", {"device": device_id, "limit": limit})

    def add_device_log(self, device_id, message, categories=()):
        """The one write, over the socket. Refused here as well as in the daemon.

        The empty-message check is deliberately duplicated rather than left to
        the daemon alone: this is the only write catchfree makes, the daemon
        runs as root, and a frame that never leaves this process is a frame
        that cannot be misrouted, logged, or replayed by anything in between.
        The daemon still checks -- see its do_add_device_log -- because this
        client is not the only thing that can open that socket.
        """
        text = log_message(message)
        if not text:
            return nothing_written()
        return self._call("add_device_log", {"device": device_id, "message": text,
                                             "categories": log_categories_of(categories)})

    def log_categories(self):
        return self._call("log_categories")

    def subscribe(self, callback):
        # The callback is registered locally no matter what. A front-end is
        # entitled to call this before login -- the daemon's subscribe is
        # owner-only, so that attempt fails with NotLoggedIn, and that failure
        # is routine here: connect() issues its own subscribe once a session
        # exists, which is what actually turns the stream on. Any other
        # refusal (a session someone else holds, say) is not routine and
        # surfaces.
        self._subscribers.append(callback)
        self._ensure()
        try:
            self._call("subscribe")
        except Talk2MError as exc:
            if not (exc.fault and exc.fault.name == "NotLoggedIn"):
                raise

    def dump(self, **kwargs):
        return self._call("dump", {"full": bool(kwargs.get("full")),
                                   "includeConfig": bool(kwargs.get("include_config")),
                                   "language": kwargs.get("language", "en")})

    def logout(self):
        # Best effort, and narrow on purpose -- the same rule the human chose for
        # Talk2M.logout in phase 1. A session that is already gone is routine; a
        # service refusing for any other reason is worth seeing.
        try:
            self._call("logout")
        except Talk2MError as exc:
            name = exc.fault.name if exc.fault else ""
            if name not in ("NotLoggedIn", "ServiceUnavailable"):
                print("warning: logout failed: %s" % exc, file=sys.stderr)
        finally:
            self.close()

    def release(self):
        # The session, and any tunnel it holds, belong to the daemon, not to this
        # client -- another terminal may still be using it. Just drop our socket;
        # the daemon's idle reaper is what cleans up an abandoned session.
        self.close()

"""ServiceBackend: the Backend interface, spoken over the daemon's socket.

The CLI and the GUI cannot tell this apart from DirectBackend, which is the point
of the seam. One socket carries both request/response and the event stream, so a
reader thread demultiplexes: frames with an id belong to a waiting caller, frames
with an event belong to the subscribers.
"""

import itertools
import socket
import sys
import threading

from . import rpc
from .backend import Backend, LoginResult
from .errors import Fault, Talk2MError
from .session import Event

DEFAULT_SOCKET = "/run/catchfree/sock"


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
            message = error.get("message", "the service refused the request")
            raise Talk2MError(message, fault=Fault(None, error.get("code", "Error"),
                                                   message, error.get("hint", ""), ""))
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

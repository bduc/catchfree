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
from .daemon import DEFAULT_SOCKET
from .errors import Fault, Talk2MError
from .session import Event


def _service_error(message, hint):
    return Talk2MError(message, fault=Fault(None, "ServiceUnavailable", message, hint, ""))


def service_available(socket_path=DEFAULT_SOCKET):
    """True when something is listening and willing to talk to us."""
    try:
        # A context manager, so a failed connect() still closes the socket
        # instead of leaking the fd.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2.0)
            sock.connect(socket_path)
        return True
    except OSError:
        return False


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
    def __init__(self, socket_path=DEFAULT_SOCKET, timeout=90.0):
        self._path = socket_path
        self._timeout = timeout
        self._sock = None
        self._rfile = None
        self._wfile = None
        self._write_lock = threading.Lock()
        self._ids = itertools.count(1)
        self._pending = {}
        self._subscribers = []
        self._arrived = threading.Semaphore(0)
        self._resubscribe = False
        self._reader_error = None

    # -- connection

    def _ensure(self):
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
        # callbacks and silently stops receiving anything.
        if self._subscribers:
            self._resubscribe = True
        threading.Thread(target=self._read_forever, name="catchfree-rpc", daemon=True).start()

    def _drop_connection(self):
        """Tear down a dead connection so the next _ensure() rebuilds one.

        Shutdown before close: the reader thread is almost always blocked in a
        read on _rfile, and closing that buffered object out from under it
        would block this call until the read unblocks on its own -- which
        without traffic is never. Shutdown operates on the socket itself, so
        it reliably makes that blocked read return end-of-file instead. Every
        step here tolerates the connection already being half (or fully) dead.
        """
        try:
            self._sock and self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        for handle in (self._rfile, self._wfile):
            try:
                handle and handle.close()
            except (OSError, ValueError):
                pass
        try:
            self._sock and self._sock.close()
        except OSError:
            pass
        self._sock = None
        self._rfile = None
        self._wfile = None

    def _read_forever(self):
        try:
            while True:
                line = self._rfile.readline(rpc.MAX_LINE + 1)
                if not line:
                    break
                if len(line) > rpc.MAX_LINE:
                    self._reader_error = "the service sent a frame larger than the protocol allows"
                    break
                try:
                    frame = rpc.decode(line)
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
        try:
            with self._write_lock:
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
            message = self._reader_error or "the catchfree service did not answer"
            raise _service_error(message,
                                 "check `systemctl status catchfreed` and its journal")
        if not frame.get("ok"):
            error = frame.get("error") or {}
            message = error.get("message", "the service refused the request")
            raise Talk2MError(message, fault=Fault(None, error.get("code", "Error"),
                                                   message, error.get("hint", ""), ""))
        return frame.get("result")

    def close(self):
        # _drop_connection is the teardown; the lock is what close() adds to it,
        # so a concurrent in-flight _call cannot have _wfile pulled out from
        # under its write and turn that into a raw "I/O operation on closed file".
        with self._write_lock:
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

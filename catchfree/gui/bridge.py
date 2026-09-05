"""Everything the web layer is allowed to ask for.

One object, JSON in and JSON out. It holds a Backend and never lets an
exception cross into the webview: a Talk2MError becomes an envelope the UI
can render, and so does anything else a Backend might raise, because an
unhandled Python exception inside a js_api call surfaces as a silent rejected
promise and an empty window, not a Python traceback anyone can see.

Every method that produces an {"ok": False, "error": {...}} envelope catches
Talk2MError specifically first -- that is the expected refusal path, and it
carries a Fault with a code and a hint worth showing a person -- and then
catches plain Exception too, because a webview call must never raise for
*any* reason, expected or not. _error() degrades a plain Exception to a
generic "Error" code with no hint -- worse for the person reading it, but
never a crash. The two clauses differ in one more way, everywhere they
appear: Talk2MError is expected and stays quiet, but a bare Exception is a
bug, and _diagnostic() prints it to stderr (credentials redacted, same as
_error()) so it is not silently undebuggable from a GUI window with no
console. snapshot(), close() and the event-callback pump (_drain) have
nothing to report an error *as*, so they still degrade to an idle reading or
give up quietly either way -- but they keep the same quiet/loud split for the
same reason: an expected failure (the daemon is not running) should not spam
stderr on every poll, while a bug still should be visible. BaseException is
left alone everywhere: a KeyboardInterrupt or SystemExit reaching in here is
the process shutting down, not something to paper over with an error
envelope.

Stdlib only, on purpose: this is where the GUI's logic lives, so it must be
testable without pywebview, a display, an account, or root.
"""

import queue
import sys
import threading

from .. import stats as stats_module
from ..errors import Talk2MError
from ..session import State, STEPS

# Bounds the mailbox _push feeds and _drain empties. Matches daemon.py's own
# Subscriber.EVENT_QUEUE: generous enough that a burst of log lines never
# hits it in practice, small enough that a GUI that stops draining forever
# cannot grow this without bound.
_EVENT_QUEUE_SIZE = 256

# How long close() waits for the pump thread to notice the stop sentinel and
# exit. Bounded on purpose: the pump can be stuck inside a wedged on_event
# callback (the whole reason this queue exists), and close() runs on window
# shutdown, where nobody is left to wait on a callback that may never return.
# The pump is a daemon thread, so giving up here just means the interpreter
# will not wait for it either, at process exit.
_PUMP_JOIN_TIMEOUT = 2.0

# How often _drain's queue.get() gives up and re-checks the closed flag, when
# the queue is otherwise idle. This is the fallback for a lost stop sentinel
# (see _STOP and close()'s docstring): a producer can win the race for the
# queue slot _stop_pump frees for _STOP, dropping the sentinel silently, so
# shutdown cannot depend on it alone. Bounded well under _PUMP_JOIN_TIMEOUT so
# a lost sentinel costs close() a short extra wait, never the full join
# timeout, and small enough that it does not delay ordinary event delivery
# (queue.get(timeout=...) still returns immediately once an item is queued).
_DRAIN_POLL_INTERVAL = 0.1

# Sentinel telling _drain to stop, distinct from any real Event. Best-effort
# only -- see _DRAIN_POLL_INTERVAL above for what backs up its loss.
_STOP = object()

# The shape every failed write returns, documented as data rather than only
# in prose so a front-end (or its own tests) has one place to check it
# against instead of reverse-engineering it from example responses.
ERROR_ENVELOPE = {"ok": False, "error": {"code": None, "message": None, "hint": None}}


def _event_dict(event):
    """An Event (catchfree.session.Event) as the web layer needs it.

    Event is (step, status, message, detail) -- there is no "at", "state" or
    "source" on it. step is one of session.STEPS or "log"; status is one of
    "start"/"ok"/"fail". Those two are what lets the GUI render a staged
    checklist of the connect sequence; message and detail are what a human
    reads next to it.

    daemon.py's own _event_frame crosses this exact Event -> dict boundary for
    the socket protocol and uses exactly this shape, deliberately with no
    timestamp: Event does not carry when it happened, so stamping time.time()
    here would be honest for a live subscribe() callback but a lie for
    logs(), which replays events that already happened, all at once, long
    after the fact. A front-end that wants "when" should stamp it on receipt
    of a live event, where a real clock reading is actually available.
    """
    return {
        "step": event.step,
        "status": event.status,
        "message": event.message,
        "detail": event.detail,
    }


def _error(exc, *secrets):
    """A Talk2MError, or (defensively) any other exception, as an envelope.

    Reads .fault via getattr with a default, so this degrades gracefully for
    a plain Exception too -- there is no separate "something unexpected broke"
    code path, just a plainer envelope.

    `secrets`, when given, are stripped from the message and the hint before
    they go anywhere. Every curated fault in errors.FAULTS is static text that
    never echoes its input, so this should never fire in practice -- but the
    password and SMS code crossing Bridge.login are the one place a future
    bug (a backend that echoes bad input back in a fault string) would
    otherwise turn into a credential sitting in a webview's console.
    """
    fault = getattr(exc, "fault", None)
    message = str(exc)
    hint = getattr(fault, "hint", "") or ""
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[redacted]")
            hint = hint.replace(secret, "[redacted]")
    return {
        "ok": False,
        "error": {
            "code": getattr(fault, "name", None) or "Error",
            "message": message,
            "hint": hint,
        },
    }


def _diagnostic(where, exc, *secrets):
    """Print an unexpected exception to stderr, credentials redacted.

    Only ever called for a bare Exception, never for a Talk2MError: a
    Talk2MError is an expected refusal -- InvalidCredentials, EwonOffline,
    SessionBusy -- that already has a curated message and hint on its way to
    the caller, and printing one every time would make ordinary refusals look
    like crashes on the console. A bare Exception reaching this file is
    always a bug somewhere -- in a Backend, or in this bridge -- and without
    this it degrades silently into the same generic "Error" envelope as
    everything else, undebuggable from a GUI window that has no console of
    its own. Mirrors ConnectSession._emit's own precedent for a listener that
    raises: print a warning, do not let it disappear.

    `secrets`, when given, are stripped first -- same contract as _error --
    so a backend bug that happens to echo a password or SMS code back in its
    exception text cannot put it on stderr either.

    Built with str(exc), like _error(), NOT %r/repr(). repr() escapes
    backslashes, quotes and control characters in the exception's message
    before the redaction below ever runs, so a literal str.replace of the
    raw secret silently fails to match its own escaped form -- a password
    with a backslash, a newline, or a quote would reach stderr readable,
    just backslash-escaped. str(exc) carries the message unescaped, exactly
    like the text `secret` itself is in, so the same literal replace that
    already works for the returned envelope works here too. The exception's
    class name is still included, so a bug is still identifiable, just not
    via repr().
    """
    text = "%s: %s: %s" % (where, type(exc).__name__, exc)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    print("warning: bridge: %s" % text, file=sys.stderr)


class Bridge(object):
    """The one object the web layer may call.

    Holds a Backend (any implementation) plus this front-end's own view of
    it -- the account/user that logged in and the fleet from the last
    successful login or fleet() call -- so snapshot() can answer instantly
    without a round trip to Talk2M (or the daemon) on every render.

    Event delivery is decoupled from whatever thread produces an event.
    DirectBackend._emit calls _push synchronously, on either the thread
    running connect() or the thread draining openvpn's stdout for the life of
    the tunnel; the next task's on_event calls pywebview's window.evaluate_js,
    which can block (a busy or closing window). A blocking on_event must
    never propagate that stall back into _push's caller, or the GUI freezes
    the exact thread that must keep running to avoid freezing the tunnel
    itself. So _push only ever hands the event to a bounded queue -- a
    non-blocking, non-raising put, exactly like daemon.py's own Subscriber
    solves the same problem for the socket protocol -- and a single
    dedicated pump thread (_drain) is the only thing that ever calls
    on_event.

    `_closed` (a threading.Event) is the one piece of state close() and
    _push share, and it does double duty. First, once set, _push becomes a
    no-op: there is no unsubscribe on the Backend interface (by design --
    out of scope here), so the backend keeps calling _push for the rest of
    this Bridge's life, including after close(); without this flag that
    would keep filling a queue nobody drains any more, for no reason, and
    keep this object reachable through the backend's own subscriber list.
    Second, _drain's own wait loop polls it as a fallback: the normal
    shutdown signal is the _STOP sentinel put on the queue, but that put is
    itself a best-effort, non-blocking one (see _stop_pump), so a producer
    can win the race for the freed slot and the sentinel can be dropped
    silently. `_lock` guards only `_pump` and the close/idempotency
    transition -- a plain, short critical section, never held across a call
    into the backend or into on_event.
    """

    ERROR_ENVELOPE = ERROR_ENVELOPE

    def __init__(self, backend, on_event=None):
        self._backend = backend
        self._on_event = on_event
        self._account = None
        self._user = None
        self._fleet = []
        self._queue = None
        self._pump = None
        self._closed = threading.Event()
        self._lock = threading.Lock()
        if on_event is not None:
            self._queue = queue.Queue(_EVENT_QUEUE_SIZE)
            self._pump = threading.Thread(target=self._drain,
                                          name="catchfree-gui-bridge", daemon=True)
            self._pump.start()
            self._backend.subscribe(self._push)

    def _push(self, event):
        """Hand one event to the pump thread. Never blocks, never raises.

        Called synchronously from the backend's own event thread -- see the
        class docstring -- so this has to return immediately no matter what
        on_event does downstream.

        A no-op once closed: there is no unsubscribe (see the class
        docstring), so this keeps getting called for the rest of the
        process's life once a session has been released. Checked first, and
        without the lock -- reading a threading.Event is already safe from
        any thread, and this must add no cost to the hot path (this runs on
        the thread draining openvpn's stdout, potentially once per log line)
        for the overwhelmingly common case of "not closed".

        Overflow policy: when the queue is full, drop the OLDEST queued event
        to make room for this one, rather than drop this one. Mirrors
        daemon.py's Subscriber.put(). Rationale: the newest event is the
        freshest checklist status or log line -- the thing a GUI that has
        fallen behind most needs to catch up to -- whereas the oldest queued
        entry is already the most stale. A GUI that cannot keep up is better
        served by catching up to "where things are now" than by replaying a
        backlog it has already fallen behind on. _EVENT_QUEUE_SIZE (256) is
        large enough that this should not fire during an ordinary connect
        sequence; it exists for a wedged on_event holding the pump thread
        while more events keep arriving.
        """
        if self._closed.is_set():
            return
        try:
            self._queue.put_nowait(event)
            return
        except queue.Full:
            pass
        try:
            self._queue.get_nowait()   # drop the oldest to make room
        except queue.Empty:
            pass
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            # Lost a race with another producer for the slot just freed.
            # Dropping this event too is fine: the overflow policy already
            # says "the GUI does not get every event when it falls behind."
            pass

    def _drain(self):
        """The only thread that ever calls on_event. Runs until close().

        queue.get() is bounded by _DRAIN_POLL_INTERVAL rather than waiting
        forever, so this loop notices _closed even if the _STOP sentinel
        that would otherwise wake it never makes it into the queue (see the
        class docstring and _stop_pump). Any event already queued before
        close() still gets delivered -- this only re-checks _closed when the
        queue actually runs dry, not on every item -- so a close() racing
        with a real event does not throw that event away.
        """
        while True:
            try:
                item = self._queue.get(timeout=_DRAIN_POLL_INTERVAL)
            except queue.Empty:
                if self._closed.is_set():
                    return
                continue
            if item is _STOP:
                return
            try:
                self._on_event(_event_dict(item))
            except Exception as exc:
                # A listener that raises must not kill this thread -- nothing
                # would go on draining the queue after that, silently
                # dropping every event from here on. Mirrors
                # ConnectSession._emit's own contract for a raising listener,
                # including printing a warning: a bug in the GUI callback
                # deserves to be visible on stderr, not swallowed twice over.
                _diagnostic("event callback", exc)

    # -- reads

    def snapshot(self):
        """One dict, same keys always, safe to poll or to render on receipt of an event."""
        try:
            status = self._backend.status()
            service_ok = True
        except Talk2MError:
            status = None
            service_ok = False
        except Exception as exc:
            _diagnostic("snapshot.status", exc)
            status = None
            service_ok = False
        try:
            statistics = self._backend.stats()
        except Talk2MError:
            statistics = stats_module.idle_stats()
        except Exception as exc:
            _diagnostic("snapshot.stats", exc)
            statistics = stats_module.idle_stats()
        return {
            "state": (status or {}).get("state", State.IDLE),
            "status": status,
            "stats": statistics,
            "fleet": list(self._fleet),
            "account": self._account,
            "user": self._user,
            "deviceCount": len(self._fleet),
            "serviceOk": service_ok,
        }

    def steps(self):
        """The ordered connect steps, straight from session.STEPS.

        Exists so a front-end can render a staged checklist that always
        matches the sequence ConnectSession actually walks, instead of a
        hand-copied literal in JS that silently drifts the next time STEPS
        changes. Pure and static -- it cannot fail, so unlike every other
        method here it returns the list directly rather than an envelope.
        """
        return list(STEPS)

    def status(self):
        try:
            return {"ok": True, "result": self._backend.status()}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            _diagnostic("status", exc)
            return _error(exc)

    def stats(self):
        try:
            return {"ok": True, "result": self._backend.stats()}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            _diagnostic("stats", exc)
            return _error(exc)

    def fleet(self):
        try:
            self._fleet = self._backend.fleet()
            return {"ok": True, "rows": list(self._fleet)}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            _diagnostic("fleet", exc)
            return _error(exc)

    def logs(self, limit=200):
        try:
            rows = [_event_dict(e) for e in self._backend.logs(limit)]
            return {"ok": True, "rows": rows}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            _diagnostic("logs", exc)
            return _error(exc)

    # -- writes

    def login(self, account, user, password, sms_code=None, send_sms=False):
        try:
            result = self._backend.login(account, user, password,
                                         sms_code=sms_code, send_sms=send_sms)
        except Talk2MError as exc:
            return _error(exc, password, sms_code)
        except Exception as exc:
            _diagnostic("login", exc, password, sms_code)
            return _error(exc, password, sms_code)
        if result.status == "two_step_required":
            # "error": None alongside "twoStep" so every ok:False response has
            # an "error" key -- a front-end doing the natural
            # `if (!result.ok) showError(result.error)` must never dereference
            # an absent key, which this branch used to leave it exposed to.
            return {"ok": False, "twoStep": result.two_step or {}, "error": None}
        self._account = account
        self._user = user
        self._fleet = list(result.fleet or [])
        return {"ok": True, "rows": list(self._fleet),
                "userId": result.user_id, "account": account, "user": user}

    def connect(self, device_id):
        try:
            return {"ok": True, "result": self._backend.connect(device_id)}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            _diagnostic("connect", exc)
            return _error(exc)

    def disconnect(self):
        try:
            self._backend.disconnect()
            return {"ok": True}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            _diagnostic("disconnect", exc)
            return _error(exc)

    def close(self):
        """Release the backend, then stop the pump thread. Not logout().

        Backend.release's own docstring is the reason it releases rather than
        logs out: a session fronted by a shared daemon outlives this one
        client, so only the explicit logout command should end it. This runs
        on every window close, so it must never raise -- there is nobody left
        to show an error to by then -- and it must never hang: the pump
        thread it is stopping may be stuck inside a wedged on_event
        (evaluate_js on a window that is, right now, closing), which by
        design may not return for an arbitrarily long time. _stop_pump()
        bounds the wait instead of joining forever.

        Idempotent and safe to call from any thread, including the pump's
        own (a GUI event handler reacting to an event by tearing its own
        window down calls close() from inside on_event, i.e. from the pump
        thread itself). `_lock` makes the "have we already started closing"
        check-and-set atomic, so of two concurrent close() calls exactly one
        runs the body below; the other returns immediately, having done and
        raised nothing. Held only around that one flag flip -- never across
        backend.release() or _stop_pump()'s own join, so this can never be
        the lock a wedged on_event is waiting behind.
        """
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
        try:
            self._backend.release()
        except Talk2MError:
            pass
        except Exception as exc:
            _diagnostic("close", exc)
        finally:
            self._stop_pump()

    def _stop_pump(self):
        """Tell _drain to stop and wait for it -- except for itself.

        `pump` is snapshotted out of `self._pump` under `_lock` and cleared
        in the same critical section, so two threads can never both see a
        non-None `self._pump` here: one gets the real thread object and
        proceeds, the other gets None and returns immediately. Before this
        lock, two concurrent close() calls could both pass the None-check,
        then race on `.join()` -- the loser calling it on the winner's
        already-cleared None.

        If `pump` turns out to be the thread calling this (close() invoked
        from inside on_event, on the pump thread itself), `.join()` is
        skipped: a thread cannot join itself -- threading raises
        RuntimeError('cannot join current thread') -- and there is nothing
        to wait for anyway, since this frame will return, on_event will
        return, and _drain's own loop will then see `_closed` set (already
        true by the time _stop_pump runs, from close()) and exit on its own.
        """
        with self._lock:
            pump = self._pump
            self._pump = None
        if pump is None:
            return
        # Best-effort: make room for the sentinel even if the queue is full
        # of undelivered events, so a wedged consumer still has something
        # telling it to exit once it eventually drains far enough to see it.
        # Best-effort only -- see _DRAIN_POLL_INTERVAL for what happens if
        # this loses the race and _STOP never lands.
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(_STOP)
            except queue.Full:
                pass
        if pump is threading.current_thread():
            return
        pump.join(_PUMP_JOIN_TIMEOUT)

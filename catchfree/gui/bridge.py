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
never a crash. The three methods with nothing to report an error *as*
(snapshot(), close(), and the event-callback wrapper) swallow both alike,
since there both branches already do the same thing: fall back to an idle
reading, or give up quietly. BaseException is left alone everywhere: a
KeyboardInterrupt or SystemExit reaching in here is the process shutting
down, not something to paper over with an error envelope.

Stdlib only, on purpose: this is where the GUI's logic lives, so it must be
testable without pywebview, a display, an account, or root.
"""

from .. import stats as stats_module
from ..errors import Talk2MError
from ..session import State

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


class Bridge(object):
    """The one object the web layer may call.

    Holds a Backend (any implementation) plus this front-end's own view of
    it -- the account/user that logged in and the fleet from the last
    successful login or fleet() call -- so snapshot() can answer instantly
    without a round trip to Talk2M (or the daemon) on every render.
    """

    ERROR_ENVELOPE = ERROR_ENVELOPE

    def __init__(self, backend, on_event=None):
        self._backend = backend
        self._on_event = on_event
        self._account = None
        self._user = None
        self._fleet = []
        if on_event is not None:
            self._backend.subscribe(self._push)

    def _push(self, event):
        try:
            self._on_event(_event_dict(event))
        except Exception:
            # A failing UI callback must never break the event thread. In
            # DirectBackend that is the same thread draining openvpn's
            # stdout: killing it here would freeze the tunnel, not just drop
            # one UI update. Mirrors ConnectSession._emit's own contract for
            # the same reason.
            pass

    # -- reads

    def snapshot(self):
        """One dict, same keys always, safe to poll or to render on receipt of an event."""
        try:
            status = self._backend.status()
            service_ok = True
        except Exception:
            status = None
            service_ok = False
        try:
            statistics = self._backend.stats()
        except Exception:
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

    def status(self):
        try:
            return {"ok": True, "result": self._backend.status()}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            return _error(exc)

    def stats(self):
        try:
            return {"ok": True, "result": self._backend.stats()}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            return _error(exc)

    def fleet(self):
        try:
            self._fleet = self._backend.fleet()
            return {"ok": True, "rows": list(self._fleet)}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            return _error(exc)

    def logs(self, limit=200):
        try:
            rows = [_event_dict(e) for e in self._backend.logs(limit)]
            return {"ok": True, "rows": rows}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            return _error(exc)

    # -- writes

    def login(self, account, user, password, sms_code=None, send_sms=False):
        try:
            result = self._backend.login(account, user, password,
                                         sms_code=sms_code, send_sms=send_sms)
        except Talk2MError as exc:
            return _error(exc, password, sms_code)
        except Exception as exc:
            return _error(exc, password, sms_code)
        if result.status == "two_step_required":
            return {"ok": False, "twoStep": result.two_step or {}}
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
            return _error(exc)

    def disconnect(self):
        try:
            self._backend.disconnect()
            return {"ok": True}
        except Talk2MError as exc:
            return _error(exc)
        except Exception as exc:
            return _error(exc)

    def close(self):
        """Release the backend. Not logout().

        Backend.release's own docstring is the reason: a session fronted by a
        shared daemon outlives this one client, so only the explicit logout
        command should end it. This runs on every window close, so it must
        never raise -- there is nobody left to show an error to by then.
        """
        try:
            self._backend.release()
        except Exception:
            pass

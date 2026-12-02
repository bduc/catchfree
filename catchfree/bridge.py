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

import json
import os
import queue
import sys
import threading
import time

from . import stats as stats_module
from .backend import DEVICE_LOG_LINES
from .errors import SESSION_LOST, Talk2MError
from .service import ServiceBackend, check_skew, describe_skew
from .session import State, STEPS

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

# How often snapshot() may ask the backend to refresh self._fleet, on this
# Bridge's own clock -- the fix for the staleness bug this module exists to
# fix: self._fleet used to be set only by login() and the login-discovery
# probe (_probe_logged_in), so a fleet row stayed exactly as it was at
# login for as long as the window then stayed open, however long a device
# went offline, a colleague connected to it, or lastSeen moved on.
#
# This is NOT backend.CONNECTION_INFO_TTL (5s): that bounds how often
# DirectBackend actually asks TALK2M for the live half of a row, one layer
# down. This bounds how often THIS Bridge asks its BACKEND at all -- which
# matters because snapshot() itself is called far more often than a fleet
# actually needs to be re-read: the desktop window polls it once a second
# while visible (desktop/model.py), and the browser calls it once per
# pushed event, which during a connect sequence (five steps, plus a log
# line per line of openvpn's own output) can be dozens of calls inside a
# minute. Every one of those, over a ServiceBackend, is a full socket round
# trip carrying the WHOLE fleet -- up to ~280 device rows for this user, not
# the handful of bytes status()/stats() cost -- so refreshing on every
# snapshot() would turn "the window is open" into a socket-traffic storm,
# doubled again the moment a second front end (this task's own premise: a
# browser tab and a Qt window, both open at once) is polling the same
# daemon.
#
# 10s -- double CONNECTION_INFO_TTL -- rather than matching it exactly:
# the daemon's own answer cannot be any fresher than CONNECTION_INFO_TTL to
# begin with, so asking at exactly that cadence would frequently spend a
# round trip re-reading a value the daemon itself has not refreshed yet.
# Doubling it means this Bridge is essentially never the reason a refresh
# comes back looking stale, while still keeping local traffic well under
# "one fleet() per poll tick" -- a fleet row goes stale for at most ~10s of
# a long-lived window, an order of magnitude tighter than "frozen until the
# process restarts," and comparable to CONNECTION_INFO_TTL's own "a handful
# of seconds" bar for what counts as fresh enough.
#
# connect()/disconnect() bypass this entirely (see _invalidate_fleet_throttle
# and their own callers below) -- mirroring DirectBackend's own
# self._connections_fetched_at = None on a change THIS session made itself:
# the interval exists to bound staleness from changes made elsewhere (another
# window, another user on the account), never a change this session just
# caused, which must show up on the very next snapshot().
_FLEET_REFRESH_INTERVAL = 10.0

# The shape every failed write returns, documented as data rather than only
# in prose so a front-end (or its own tests) has one place to check it
# against instead of reverse-engineering it from example responses.
ERROR_ENVELOPE = {"ok": False, "error": {"code": None, "message": None, "hint": None}}

# The settings this front-end is allowed to persist, and their defaults --
# every one a plain string, so neither this file nor a front-end has to
# special-case a type per field. This dict IS the schema: get_settings()
# never returns a key that is not here, and set_settings() never writes one
# that is not here either. That second half is the actual security property
# -- see set_settings' own docstring -- so if you are adding a field, add it
# here, and never add "password", "smsCode", or anything certificate-shaped;
# CLAUDE.md's ground rules apply to this file exactly as much as to rpc.scrub.
#
# The settings SHEET was removed from the web UI on 2026-09-07: it wrote
# these values to ~/.config/catchfree/config.json, and nothing ever read that
# file back. openvpn and the Talk2M API connection both live in the root
# daemon, not in this process, so an openvpn-path/protocol/apiHost/
# clientRevision override entered here could never take effect without a
# daemon protocol change to carry settings across the socket -- which has not
# been designed. get_settings()/set_settings() and their tests stay: they are
# correct, they are the eventual wire contract, and deleting them as "dead
# code" would just mean rewriting the same tested logic once that daemon
# change lands. See tests/js/markup.test.js for the regression test that
# keeps the control from quietly coming back before it does something.
SETTINGS_DEFAULTS = {
    "openvpnPath": "",         # "" = search PATH, same default as vpn.find_openvpn()
    "protocol": "auto",        # "udp" | "tcp" | "auto"
    "apiHost": "",             # CATCHFREE_SERVER escape hatch; "" = the built-in host
    "clientRevision": "",      # CATCHFREE_REVISION escape hatch; "" = the built-in one
    "logVerbosity": "normal",  # "quiet" | "normal" | "verbose"
    # Device ids this desktop front end has connected to, most recent first,
    # comma-separated. A STRING and not a list, because every field in this
    # schema is a plain string and _valid_setting() enforces exactly that --
    # adding the first non-string field would mean a type check per key here
    # and a type check per key in every front end, for one value. The desktop
    # front end owns the encoding (see desktop/fleet.py's recent_ids/
    # recent_setting, which also cap it) and treats anything unparsable as an
    # empty list, the same way _load_settings treats an unreadable file.
    #
    # This is device IDENTIFIERS, nothing else: no names, no addresses, and
    # certainly nothing credential-shaped. It is the one piece of front-end
    # state that is genuinely worthless if it does not survive a restart --
    # "the sites I actually use" is the whole value of a recent list, and a
    # tray that forgets it every login has none. Before this, menu.py's
    # recent_devices() carried a paragraph explaining that there was nowhere
    # to put it; there is now.
    "recentDevices": "",
}

# The only accepted values for the two fields that are not free text. Any
# other value for these two keys is dropped exactly like an unknown key would
# be -- a stray value here would otherwise reach vpn.py or protocol.py as an
# opaque string nothing downstream expects.
_PROTOCOL_CHOICES = ("udp", "tcp", "auto")
_LOG_VERBOSITY_CHOICES = ("quiet", "normal", "verbose")

_CONFIG_DIR_NAME = "catchfree"
_CONFIG_FILE_NAME = "config.json"


def config_dir():
    """~/.config/catchfree, honouring XDG_CONFIG_HOME.

    Public because it is not only settings any more: the desktop front end
    looks for an optional branding icon under the same directory (see
    qt.branding_icon_path). One function so the XDG rule is written once --
    a second copy in the desktop package would be free to drift from this one,
    and would then disagree about where a person's own files are.

    Not cached at import time: a caller (a test, or a real desktop session
    with XDG_CONFIG_HOME set) that sets the env var before asking must get the
    answer that reflects it, which a module-level constant could not.
    """
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, _CONFIG_DIR_NAME)


def _default_settings_path():
    """~/.config/catchfree/config.json. See config_dir()."""
    return os.path.join(config_dir(), _CONFIG_FILE_NAME)


def _valid_setting(key, value):
    """Whether `value` may be stored under `key`, checked at both read and write.

    Two checks: the value has to be a string (every field in SETTINGS_DEFAULTS
    is), and the two enum-shaped fields have to be one of their known values.
    Anything else is not an error -- callers drop the field and keep whatever
    was already there (the default, or an earlier valid write), the same
    "degrade quietly" rule _load_settings applies to the file as a whole.
    """
    if not isinstance(value, str):
        return False
    if key == "protocol" and value not in _PROTOCOL_CHOICES:
        return False
    if key == "logVerbosity" and value not in _LOG_VERBOSITY_CHOICES:
        return False
    return True


def _load_settings(path):
    """Read settings from `path`. Never raises; a bad file reads as defaults.

    A missing file, one that is not valid JSON, and valid JSON that is not an
    object are all the same case here: the defaults, exactly as if nothing had
    ever been saved. A person's tunnel setup must not break because this file
    got corrupted, truncated by a crash mid-write, or -- since this is called
    on every get_settings(), not just at startup -- briefly unreadable for a
    reason that has nothing to do with catchfree at all.

    Unknown keys, and known keys holding a value _valid_setting rejects, are
    dropped rather than carried through to the caller -- the same rule
    set_settings enforces on write, applied again here so a file this process
    did not itself write (hand-edited, or from a version that understands
    more fields than this one) cannot hand an unexpected key to the front-end
    just because it made it onto disk some other way.
    """
    settings = dict(SETTINGS_DEFAULTS)
    try:
        with open(path, "r") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return settings
    if not isinstance(raw, dict):
        return settings
    for key in SETTINGS_DEFAULTS:
        value = raw.get(key)
        if key in raw and _valid_setting(key, value):
            settings[key] = value
    return settings


def _save_settings(path, settings):
    """Write `settings` to `path` as 0600, creating a 0700 directory if needed.

    Raises on a real I/O failure (a read-only filesystem, a file sitting where
    the directory needs to be) rather than degrading quietly the way
    _load_settings does: this is only ever called from Bridge.set_settings,
    which is already wrapped exactly like every other write on that object --
    the exception becomes an {"ok": False, "error": ...} envelope there. A
    second silent-failure path here would just hide a real write failure from
    the person who asked for it.

    The permission bits are set explicitly with chmod rather than trusted to
    the mode argument of os.makedirs/os.open: both of those are masked by the
    process's umask before the kernel ever applies them, so a umask of 022
    (an ordinary default) would otherwise leave the directory group/world-
    readable and the file group/world-readable despite asking for 0700/0600
    right here.
    """
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(path, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(settings, fh, indent=2, sort_keys=True)
        fh.write("\n")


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
    it -- the account/user this Bridge itself logged in as (None if the
    session predates it, see _probe_logged_in), and the fleet from the last
    successful login, fleet() call, login probe, or throttled background
    refresh -- so snapshot() can answer instantly without a round trip to
    Talk2M (or the daemon) on every render.

    That fleet is kept current, not merely populated once: snapshot() asks
    the backend to refresh it, throttled to _FLEET_REFRESH_INTERVAL (see
    that constant's own comment for why 10s and why a throttle rather than
    either "once at login" or "every render"). _store_fleet() is the one
    place self._fleet is ever written, from every source that can supply a
    fresh answer -- login(), the login-discovery probe, an explicit fleet()
    RPC, and _refresh_fleet()'s own throttled read -- so that no matter
    which of those most recently ran, the next one always sees an
    up-to-date throttle clock and never spends a redundant round trip
    confirming what was just established. `_fleet_lock` guards only that
    clock and the swap of self._fleet itself -- never held across the
    backend.fleet() call that fills it, for the same reason `_lock` below
    is never held across a call into the backend: a ServiceBackend's
    fleet() is a socket round trip, callable at once from a Qt worker
    thread, an HTTP handler thread, and this Bridge's own pump thread.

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

    def __init__(self, backend, on_event=None, settings_path=None,
                 default_account=None, default_user=None, clock=time.monotonic):
        self._backend = backend
        # The class name, not a friendlier label invented here: this is a
        # debugging aid, folded into snapshot() and read by the log pane's
        # Copy button (see app.js's logReport()) for a paste-ready bug
        # report -- "which backend" is exactly the question the class name
        # answers, and a second taxonomy in this file would just be another
        # thing to keep in sync with backend.py/service.py's actual classes.
        self._backend_kind = type(backend).__name__
        self._on_event = on_event
        self._account = None
        self._user = None
        # What ~/.catchfree.json or CATCHFREE_ACCOUNT/CATCHFREE_USER resolved
        # to, if anything -- set once at construction, from the same
        # cli.load_credentials()/resolve_credentials() every other subcommand
        # already uses (see web/server.py's run()). Never the password: these
        # two exist for exactly one purpose, pre-filling the login form's
        # account/user fields so a refused auto-login only leaves the
        # password to correct (see snapshot()'s own "defaultAccount"/
        # "defaultUser" and CLAUDE.md's rule that a credential never reaches
        # the browser -- there is no default_password parameter here, on
        # purpose, and there must never be one).
        self._default_account = default_account
        self._default_user = default_user
        # The outcome of startup_login(), for a login screen that has not
        # been shown yet to explain itself with -- see snapshot()'s
        # "loginError"/"twoStep" and startup_login()'s own docstring. Both
        # start None: no auto-login has been attempted (no stored credentials,
        # or this Bridge was never asked to try).
        self._startup_error = None
        self._startup_two_step = None
        self._fleet = []
        # time.monotonic() by default -- this only ever measures an elapsed
        # interval against _FLEET_REFRESH_INTERVAL, never a wall-clock
        # reading, so it must never be confused by an NTP step, DST, or a
        # suspended laptop (see backend.DirectBackend's own `clock`
        # parameter for the same reasoning, one layer down). Injectable so
        # tests can move "time" deterministically instead of sleeping real
        # seconds to observe the throttle.
        self._clock = clock
        # When self._fleet was last written by _store_fleet(), on self._clock
        # -- None means "never", which _refresh_fleet() always treats as
        # "the throttle has elapsed" so the very first refresh after a login
        # is never held back by an interval that has not started yet.
        # connect()/disconnect() reset this to None on success (see
        # _invalidate_fleet_throttle) so a change THIS session just made is
        # never delayed behind the throttle either.
        self._fleet_refreshed_at = None
        # Guards only `_fleet_refreshed_at` and the swap of `_fleet` -- never
        # the backend.fleet() call in between. See the class docstring.
        self._fleet_lock = threading.Lock()
        # Tri-state, not a bool: None means "never probed", so snapshot() knows
        # to ask once; True/False is the cached answer after that. See
        # _probe_logged_in() for what "ask" means and why it is safe to cache.
        # True is NOT forever: _saw() drops it back to False the moment any
        # call is refused for want of a session.
        self._logged_in = None
        # When _probe_logged_in last asked, or when _saw() last found the
        # session gone -- the clock a False answer is re-checked against.
        self._probed_at = None
        # Tri-state like _logged_in, for the same reason: the daemon's own
        # hello() cannot change mid-session short of an actual restart -- an
        # edge case not worth another round trip on every poll -- so it is
        # asked once and cached. None means "never asked"; a dict is the
        # cached answer. See _skew() for how this combines with self._fleet,
        # which DOES change over the life of this Bridge and so is read fresh
        # every time instead of being cached here too.
        self._hello = None
        self._queue = None
        self._pump = None
        self._closed = threading.Event()
        self._lock = threading.Lock()
        # Resolved once here, not on every call: cheap, and it means a test
        # (or a real session) that sets XDG_CONFIG_HOME before constructing
        # this Bridge gets a stable answer for its whole lifetime.
        self._settings_path = settings_path or _default_settings_path()
        if on_event is not None:
            self._queue = queue.Queue(_EVENT_QUEUE_SIZE)
            self._pump = threading.Thread(target=self._drain,
                                          name="catchfree-bridge-pump", daemon=True)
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
        except Talk2MError as exc:
            self._saw(exc)
            status = None
            service_ok = False
        except Exception as exc:
            _diagnostic("snapshot.status", exc)
            status = None
            service_ok = False
        try:
            statistics = self._backend.stats()
        except Talk2MError as exc:
            # The daemon answers stats() owner-only, so behind a ServiceBackend
            # this is the poll that notices a restarted or reaped session first.
            self._saw(exc)
            statistics = stats_module.idle_stats()
        except Exception as exc:
            _diagnostic("snapshot.stats", exc)
            statistics = stats_module.idle_stats()
        # Ahead of the dict literal below, deliberately: a successful probe
        # updates self._fleet (see _probe_logged_in), and "fleet"/"deviceCount"
        # below must read that update. A dict literal evaluates its values in
        # source order, so calling the probe from inside "loggedIn"'s own
        # value -- after "fleet" already read the old self._fleet -- would
        # snapshot the fleet a beat too early on the exact render this whole
        # fix is for: the first one after a rediscovered session.
        logged_in = self._probe_logged_in(service_ok)
        # THIS call is the fix for the staleness bug this task exists to
        # close: without it, self._fleet is set once (by login() or the
        # probe just above) and never again for the rest of this Bridge's
        # life, however long the window stays open. Only reachable once a
        # session is known to exist -- a Bridge nobody has logged into has
        # no fleet to refresh, and _probe_logged_in already returned False
        # without spending a call finding that out. Throttled to
        # _FLEET_REFRESH_INTERVAL inside _refresh_fleet() itself, so calling
        # it unconditionally on every snapshot() here is exactly right: the
        # throttle, not this call site, is what keeps a render (or a burst
        # of connect events) from turning into one fleet() round trip each.
        if logged_in:
            self._refresh_fleet()
            # Read again: the refresh is often the call that finds the session
            # gone (an expired token, a restarted daemon -- see _saw), and this
            # snapshot is the one that should say so.
            logged_in = bool(self._logged_in)
        return {
            "state": (status or {}).get("state", State.IDLE),
            "status": status,
            "stats": statistics,
            "fleet": list(self._fleet),
            # account/user are only ever set by THIS Bridge's own login() (see
            # below) -- the daemon has no method that reports who a session
            # already in progress belongs to (checked daemon.py's do_* methods:
            # do_login/do_fleet/do_status/... none of them, and there is no
            # do_whoami). So a session this Bridge discovered rather than
            # started (see _probe_logged_in) is genuinely "logged in, identity
            # unknown" -- both stay None rather than a guess, and the front end
            # has to render that honestly instead of printing "None / None".
            # Fixing this for real needs a daemon protocol change (a do_whoami,
            # or folding account/user into do_status's reply) that is out of
            # scope here; a later session that wants to show the who-line for
            # a rediscovered session should start there.
            "account": self._account,
            "user": self._user,
            "loggedIn": logged_in,
            "deviceCount": len(self._fleet),
            "serviceOk": service_ok,
            "backendKind": self._backend_kind,
            # The account/user this Bridge was constructed with (from
            # ~/.catchfree.json or CATCHFREE_ACCOUNT/CATCHFREE_USER -- see
            # __init__), for a login screen to pre-fill. Deliberately NOT
            # "account"/"user" above, which mean "who this session belongs
            # to" and stay None until a login (this Bridge's own, or a
            # rediscovered one) actually proves it -- these two are only ever
            # a form default, present or not regardless of whether login ever
            # succeeds. NEVER a defaultPassword: the whole point of this pair
            # is that the browser gets the two fields safe to show and never
            # the third.
            "defaultAccount": self._default_account,
            "defaultUser": self._default_user,
            # startup_login()'s own outcome, so a login screen the auto-login
            # already tried and failed against can say so the moment it is
            # first shown, without an extra round trip: the failure already
            # happened before the page ever loaded (see web/server.py's
            # run()). Both None until startup_login() runs, and stay whatever
            # it last recorded even after a manual login attempt -- the login
            # surface stops being shown the moment loggedIn turns True, so a
            # stale value here is never rendered again for the rest of this
            # Bridge's life (see startup_login()'s own docstring).
            "loginError": self._startup_error,
            "twoStep": self._startup_two_step,
            # A window that is quietly missing features has to say so, the
            # same reasoning as "fake data" above -- see _skew()'s own
            # docstring. None (not a dict) when there is nothing to compare;
            # app.js's renderSkewBand() treats those as the same "nothing to
            # show" case FAKE_DATA_LABEL's own renderer does.
            "skew": self._skew_payload(),
        }

    def _skew(self):
        """This Bridge's ServiceSkew against the daemon behind it, or None.

        None when there is nothing to compare: self._backend is not a
        ServiceBackend (DirectBackend and FakeBackend are always exactly this
        build -- the same REAL_BACKEND_KINDS distinction app.js's own
        renderDataMark() already draws), or hello() itself could not be
        reached, which is the ordinary "service unreachable" case snapshot()'s
        own "serviceOk" already reports and this has nothing to add to.

        hello() is asked once and cached in self._hello -- see __init__'s own
        comment: the daemon's own advertised methods/version cannot change
        mid-session short of an actual restart, which is not worth another
        round trip on every poll. The fleet half of the comparison is the
        opposite: recomputed from self._fleet fresh on every call, because
        that IS cheap (a dict-key check over rows already in memory, no RPC)
        and self._fleet changes over this Bridge's life -- caching it here
        the same way as self._hello would go stale the moment a later
        fleet() call updated it.
        """
        if not isinstance(self._backend, ServiceBackend):
            return None
        if self._hello is None:
            try:
                self._hello = self._backend.hello()
            except Talk2MError:
                return None
            except Exception as exc:
                _diagnostic("skew.hello", exc)
                return None
        return check_skew(self._hello, rows=self._fleet or None)

    def _skew_payload(self):
        """_skew(), as JSON -- None stays None, so the front end has one check."""
        skew = self._skew()
        if skew is None:
            return None
        return {
            "stale": skew.stale,
            "message": describe_skew(skew),
            "missing": list(skew.missing),
            "clientVersion": skew.client_version,
            "daemonVersion": skew.daemon_version,
            # Direction, decided once in service.py rather than re-derived per
            # medium. app.js writes its own sentence (see renderSkewBand) --
            # that duplication is deliberate, one wording per medium -- but it
            # must not also re-decide the FACT, which is how the band came to
            # say "older" for a daemon that was newer.
            "relation": skew.relation,
            "buildDiffers": skew.build_differs,
        }

    def _store_fleet(self, rows):
        """The one place self._fleet is ever written -- from login(), the
        login-discovery probe, an explicit fleet() RPC, or _refresh_fleet()'s
        own throttled read, whichever most recently produced a real answer.

        Also stamps the fleet-refresh throttle clock (self._fleet_refreshed_at)
        to "now": every one of those callers just gave self._fleet an answer
        as fresh as this moment, so the throttle must treat it that way too
        -- otherwise _refresh_fleet(), running moments later inside the same
        or the very next snapshot(), would see a throttle that still looks
        "expired" and spend a redundant round trip confirming what login()
        or the probe just established. That redundant call is exactly what
        test_the_login_probe_is_cached_not_repeated and
        test_a_bridge_that_logs_in_itself_never_probes (test_bridge.py) guard
        against.

        `_fleet_lock` here is deliberately the entire critical section: the
        backend call that produced `rows` already happened in the caller,
        outside any lock, so there is nothing blocking to hold this one
        across.
        """
        with self._fleet_lock:
            self._fleet = rows
            self._fleet_refreshed_at = self._clock()

    def _invalidate_fleet_throttle(self):
        """Force the next _refresh_fleet() to run regardless of how recently
        the last one did.

        Called by connect() and disconnect() on their own success, mirroring
        DirectBackend._refresh_connections' own `self._connections_fetched_at
        = None` one layer down: THIS session just changed the account's
        connection state, and the whole point of this task is that the
        change must be visible on the very next snapshot(), not up to
        _FLEET_REFRESH_INTERVAL seconds later. The throttle exists to bound
        staleness from changes made elsewhere (another window, another user
        on the account); a change this session made itself is never worth
        delaying.
        """
        with self._fleet_lock:
            self._fleet_refreshed_at = None

    def _refresh_fleet(self):
        """Ask the backend for a fresh fleet, at most once every
        _FLEET_REFRESH_INTERVAL seconds of self._clock.

        The check-and-stamp of the throttle clock is one atomic critical
        section (`with self._fleet_lock`), and the stamp happens BEFORE the
        backend is ever called -- both on purpose, mirroring
        DirectBackend._refresh_connections' own "stamped before the call,
        success or failure alike" contract one layer down:

        - Atomic check-and-stamp is what makes concurrent callers safe. Two
          threads racing into this method cannot both see the throttle as
          "expired": whichever gets the lock first stamps it immediately, so
          the second one finds it already fresh and returns without ever
          calling self._backend.fleet() at all -- at most one refresh per
          interval, however many threads ask, and never a "torn" read where
          two answers interleave into self._fleet.
        - Stamping before the call, rather than only after a success, means
          a FAILING refresh backs off by the same interval as a successful
          one: a role-gated or flaky backend must not be retried on every
          single snapshot() while it keeps failing, the same "do not hammer
          it" rule backend.py's own _fetch_firmware/_fetch_users/
          _fetch_log_categories already follow for their own best-effort
          fetches.

        The lock is released before self._backend.fleet() is ever called --
        never held across a backend call, the hard-won invariant this
        project already keeps for DirectBackend._sampler_lock and every
        other lock in this file (see the class docstring, and close()'s own
        `_lock`). A ServiceBackend's fleet() is a socket round trip; holding
        a lock across it would serialize every concurrent snapshot() caller
        (a Qt worker thread, an HTTP handler thread, this Bridge's own pump)
        behind whichever one happened to reach here first.

        Never raises, and a failure leaves self._fleet exactly as it was:
        the same "keep the last known-good answer" contract
        DirectBackend._refresh_connections makes for the live half of a row,
        applied one layer up. A caller of snapshot() cannot distinguish "just
        refreshed" from "refresh failed, still showing the last good fleet"
        -- both look like a complete, usable snapshot, and neither should
        need separate handling.
        """
        with self._fleet_lock:
            now = self._clock()
            if (self._fleet_refreshed_at is not None
                    and now - self._fleet_refreshed_at < _FLEET_REFRESH_INTERVAL):
                return
            self._fleet_refreshed_at = now
        try:
            fleet = self._backend.fleet()
        except Talk2MError as exc:
            self._saw(exc)
            return
        except Exception as exc:
            _diagnostic("snapshot.fleet", exc)
            return
        with self._fleet_lock:
            self._fleet = fleet

    def _saw(self, exc):
        """Note a refusal; if it says the session is gone, stop saying it is not.

        Without this, _logged_in went True once and stayed True for the life of
        the Bridge: a daemon restart, the daemon's idle reaper, or Talk2M
        expiring the token all left snapshot() reporting a logged-in session
        over a frozen fleet, while every action failed with "not logged in" --
        the web UI never showed its login screen again, and the tray had no
        transition to react to. Only the SESSION_LOST faults count: a device
        someone else holds, or a role-gated read, says nothing about the
        session that asked.

        Also stamps the re-probe clock, so the first probe of the now-False
        answer waits out the same interval as every later one (see
        _probe_logged_in).
        """
        fault = getattr(exc, "fault", None)
        if fault is not None and fault.name in SESSION_LOST:
            self._logged_in = False
            self._probed_at = self._clock()

    def _probe_logged_in(self, service_ok):
        """Whether a Talk2M session exists, discovered rather than remembered.

        self._account/self._user are only ever set by a login() this Bridge
        itself performed -- but the daemon is long-lived and outlives every
        client, so the normal case is a session that already existed before
        this Bridge (and this GUI window) came along. Without this, snapshot()
        could only ever answer "logged in" for a login it did itself, which is
        exactly the bug this method exists to fix (see the GUI design doc's
        "Startup" section).

        The probe is Backend.fleet(): a read-only call (CLAUDE.md's ground
        rules apply here as much as anywhere -- only ever call the getters),
        and one that already raises Talk2MError when there is no session (see
        DirectBackend._require_session / FakeBackend._require_login, and
        ServiceBackend.fleet, which forwards the daemon's own fault for the
        same case). A hit is doubly useful: it also seeds self._fleet, so a
        rediscovered session renders its fleet immediately instead of an empty
        list until something else happens to call fleet().

        The fleet this seeds also stamps _refresh_fleet()'s own throttle (see
        _store_fleet) -- so the snapshot() call that just ran this probe does
        not immediately follow it with a second, redundant fleet() call of
        its own.

        Cached in self._logged_in once known, because snapshot() is called on
        every render and every pushed event -- polling fleet() that often
        would turn a render into an RPC storm. True is cached until _saw()
        hears that the session is gone; False is re-asked at most once every
        _FLEET_REFRESH_INTERVAL, because a session can come back without this
        Bridge doing anything -- the web UI's login screen, or `catchfree
        list`, logging the same daemon in -- and a tray whose own re-login
        could not finish (two-step, say) depends on noticing exactly that. Not cached, and not even
        attempted, while the service itself is not answering (`service_ok`
        False): a down daemon says nothing about whether a session exists once
        it comes back, and caching False here would strand a Bridge that
        happened to render its first snapshot while the daemon was briefly
        unreachable on the login screen for the rest of this window's life.
        Once login() succeeds it sets self._logged_in itself (see login()),
        so this is not called again until the session is lost.

        There is no logout() on Bridge today (see the class docstring: close()
        is release, not logout, and nothing in app.js's wiring calls one) --
        if one is ever added, it must reset self._logged_in to None here so
        the next snapshot() probes again instead of reporting a stale True.

        Never raises: a probe failure -- expected (Talk2MError) or a bug
        (anything else, diagnosed like every other unexpected exception in
        this file) -- degrades to "not logged in", the safe reading for a
        method that decides whether the login screen shows.
        """
        if self._logged_in:
            return True
        if not service_ok:
            return False
        now = self._clock()
        if self._logged_in is False and self._probed_at is not None \
                and now - self._probed_at < _FLEET_REFRESH_INTERVAL:
            return False
        self._probed_at = now
        try:
            self._store_fleet(self._backend.fleet())
            self._logged_in = True
        except Talk2MError:
            self._logged_in = False
        except Exception as exc:
            _diagnostic("snapshot.loggedIn", exc)
            self._logged_in = False
        return self._logged_in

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
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("status", exc)
            return _error(exc)

    def stats(self):
        try:
            return {"ok": True, "result": self._backend.stats()}
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("stats", exc)
            return _error(exc)

    def fleet(self):
        try:
            rows = self._backend.fleet()
            # An explicit ask, so it always goes to the backend regardless of
            # _refresh_fleet()'s own throttle -- but it still counts as a
            # fresh answer for that throttle's own purposes (see
            # _store_fleet), so the automatic refresh inside the next
            # snapshot() does not immediately repeat this same call.
            self._store_fleet(rows)
            return {"ok": True, "rows": list(rows)}
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("fleet", exc)
            return _error(exc)

    def logs(self, limit=200):
        try:
            rows = [_event_dict(e) for e in self._backend.logs(limit)]
            return {"ok": True, "rows": rows}
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("logs", exc)
            return _error(exc)

    def device_log(self, device_id, limit=DEVICE_LOG_LINES):
        """Talk2M's own logbook for one device. Read-only, like everything above.

        No web asset calls this yet -- the disconnect prompt is a separate
        follow-up -- but it is the read half of the same wire contract that
        prompt will use, and it belongs next to the write below so the two are
        reviewed as one thing.
        """
        try:
            return {"ok": True, "result": self._backend.device_log(device_id, limit=limit)}
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("device_log", exc)
            return _error(exc)

    def log_categories(self):
        try:
            return {"ok": True, "categories": list(self._backend.log_categories())}
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("log_categories", exc)
            return _error(exc)

    # -- settings: local config, not the Talk2M session -- no Backend call at all

    def get_settings(self):
        """The persisted settings, or SETTINGS_DEFAULTS if nothing is saved yet.

        Practically never fails -- _load_settings already degrades every bad-
        file case to defaults on its own -- but still wrapped like every other
        method here: a Bridge method must never raise across the webview
        boundary, full stop, not "except for the cases we didn't think of".
        """
        try:
            return {"ok": True, "settings": _load_settings(self._settings_path)}
        except Exception as exc:
            _diagnostic("get_settings", exc)
            return _error(exc)

    def set_settings(self, patch):
        """Merge `patch` onto the persisted settings and write the result back.

        `patch` may be partial: only the keys it carries change, everything
        else already on disk (or still at its default) is kept as is. Keys
        SETTINGS_DEFAULTS does not name -- "password" chief among the ones
        that must never appear there -- and values _valid_setting rejects for
        the two enum fields are silently dropped rather than stored. That is
        the actual security property this method exists to enforce: a future
        front-end bug that hands this a password, an SMS code, or certificate
        material under some plausible-looking key cannot persist it, because
        this method only ever looks at names in SETTINGS_DEFAULTS -- every
        other key in `patch` is invisible to it, not merely ignored after
        inspection.
        """
        try:
            current = _load_settings(self._settings_path)
            if isinstance(patch, dict):
                for key in SETTINGS_DEFAULTS:
                    if key in patch and _valid_setting(key, patch[key]):
                        current[key] = patch[key]
            _save_settings(self._settings_path, current)
            return {"ok": True, "settings": current}
        except Exception as exc:
            _diagnostic("set_settings", exc)
            return _error(exc)

    # -- writes

    def startup_login(self, account, user, password, sms_code=None, send_sms=False):
        """Attempt a login before anything has asked for one, from stored credentials.

        Called at most once, by web/server.py's run() right after this Bridge
        is constructed and before the HTTP server starts accepting -- so the
        very first snapshot() a browser ever fetches already reflects the
        outcome, with no visible login screen at all when it succeeds (see
        the task this implements: "why do I need to log in to the GUI if I
        have a ~/.catchfree.json"). This is a thin wrapper around login()
        itself -- same envelope, same redaction, same "never raises" contract
        -- that additionally remembers the outcome in self._startup_error /
        self._startup_two_step, because login()'s return value would
        otherwise be seen by nobody: there is no browser attached yet to hand
        it to. See snapshot()'s "loginError"/"twoStep" for where it resurfaces.

        The password lives only in this call's argument and the one it
        forwards to login() -- never assigned to self, never returned, never
        logged. Never raises, because login() itself never does.
        """
        result = self.login(account, user, password, sms_code=sms_code, send_sms=send_sms)
        if result.get("ok"):
            self._startup_error = None
            self._startup_two_step = None
        elif result.get("twoStep") is not None:
            self._startup_two_step = result["twoStep"]
            self._startup_error = None
        else:
            self._startup_error = result.get("error")
            self._startup_two_step = None
        return result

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
        # _store_fleet(), not a direct assignment: this also stamps the
        # fleet-refresh throttle (see _refresh_fleet), so a snapshot() taken
        # moments later does not spend a redundant fleet() call re-confirming
        # what login() just established.
        self._store_fleet(list(result.fleet or []))
        # Known now, without a probe: this call is itself the proof. Also
        # short-circuits _probe_logged_in for the rest of this Bridge's life,
        # so a snapshot() taken moments later does not spend a fleet() call
        # confirming what login() already established.
        self._logged_in = True
        return {"ok": True, "rows": list(self._fleet),
                "userId": result.user_id, "account": account, "user": user}

    def connect(self, device_id):
        try:
            result = self._backend.connect(device_id)
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("connect", exc)
            return _error(exc)
        # THIS session just changed the account's connection state -- the
        # next snapshot() must show it immediately, not up to
        # _FLEET_REFRESH_INTERVAL seconds later. See
        # _invalidate_fleet_throttle's own docstring.
        self._invalidate_fleet_throttle()
        return {"ok": True, "result": result}

    def disconnect(self):
        try:
            self._backend.disconnect()
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("disconnect", exc)
            return _error(exc)
        self._invalidate_fleet_throttle()   # see connect()'s own comment
        return {"ok": True}

    def add_device_log(self, device_id, message, categories=None):
        """Write one line to a device's Talk2M logbook. The only write here.

        Everything else on this object either reads, or acts on a tunnel this
        process can undo. This one is permanent: the line is visible to everyone
        on the account and the SDK exposes no way to delete or edit it. So it
        must only ever be reached from a control a person filled in and
        submitted -- never from a render, a poll, a snapshot(), or a close().

        `written: False` in an ok envelope is not an error: it is what an empty
        or whitespace-only message gets, and a front end should read it as "you
        left the box blank", not as a failure to report.
        """
        try:
            result = self._backend.add_device_log(device_id, message,
                                                  categories=categories or ())
            return {"ok": True, "result": result}
        except Talk2MError as exc:
            self._saw(exc)
            return _error(exc)
        except Exception as exc:
            _diagnostic("add_device_log", exc)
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

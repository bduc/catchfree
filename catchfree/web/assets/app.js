/* catchfree -- the render skeleton.
 *
 * This file holds no protocol knowledge whatsoever. It calls window.catchfree
 * -- which is bridge.py, over a loopback HTTP server on 127.0.0.1 (see the
 * "the bridge" section below and catchfree/web/server.py) -- receives plain
 * JSON, and puts it in the DOM. It never parses a fault code, never decides
 * what a step means. If something here starts to look like a rule about
 * Talk2M, it belongs in Python.
 *
 * There is no fixture and no stand-in bridge in any environment: a
 * developer's browser, a headless test and the user's own window all call
 * the same Python over the same socket. That is the whole reason this GUI
 * moved off pywebview -- see docs/superpowers/specs/2026-09-07-gui-over-
 * loopback-http.md.
 *
 * Everything is one function over one snapshot: render() reads ui.snapshot and
 * rewrites the surfaces from it, so there is exactly one path from state to
 * pixels and no incremental DOM patching to get out of step with the truth.
 *
 * With ONE exception, and it is load-bearing: render() must never wait on the
 * bridge. catchfree.snapshot() is two blocking RPCs over ServiceBackend's
 * single socket, and daemon.py serves one request per connection at a time --
 * so for the whole 5 to 20 seconds a connect takes, no snapshot() is answered
 * at all. Rendering the connect from a snapshot would therefore render it
 * never: the card would sit on the collapsed idle line for the entire attempt
 * and then jump to "connected". So an arriving Event paints the card
 * immediately out of what this file already holds (ui.logs, ui.lastDevice,
 * ui.localState), and refresh() is only ever the correction that follows.
 * See ui.localState and refresh() for how the two are kept from fighting.
 */

"use strict";

var ui = {
  snapshot: null,   // the last snapshot(), verbatim
  steps: [],        // the connect steps, from the bridge -- never a literal here
  filter: "",       // the search box, lowercased
  fleetFilter: "all",  // the fleet chip: "all" | "online" | "offline" | "connected"
  fleetSort: "name",   // the fleet sort: "name" | "lastSeen"
  logs: [],         // events, oldest first, capped
  logSource: "all",
  // Two different things, deliberately kept apart: `selected` is the
  // keyboard cursor (Up/Down move it, Enter connects it), `expanded` is
  // which row's inline detail panel is open (a mouse click sets it). A
  // click sets both -- clicking a row is also a reasonable place for the
  // keyboard cursor to continue from -- but arrow keys move only the
  // first, so a row can be the keyboard cursor without being the one
  // showing detail, or vice versa. Each is a single id (or null): only
  // one row is ever selected, and only one is ever expanded.
  selected: null,
  expanded: null,
  // Talk2M's own per-device logbook, keyed by device id (string), fetched
  // only when that device's row is expanded -- see loadDeviceLog(). Each
  // entry is {status: "loading"|"ok"|"empty"|"refused", lines, error}.
  // Never fetched for the whole fleet: with ~280 sites, that would turn one
  // render into 280 API calls.
  deviceLogs: {},
  // The note prompt offered on the card after a successful disconnect --
  // {device: {id, name}, message, category, categories, pending, error} or
  // null. See openNotePrompt()/requestDisconnect(). Never auto-filled: a
  // note exists because a person wrote one.
  notePrompt: null,
  // The account's own log categories (bridge.log_categories()), fetched
  // once, lazily, the first time a note prompt opens, and reused after that
  // -- null means "not asked yet", an array (possibly empty) means "asked,
  // and this is the answer". Never a hardcoded list.
  noteCategories: null,
  lastFail: null,   // the last "fail" event, until the next attempt starts
  lastError: null,  // the last refused connect()/disconnect(), same lifetime
  lastDevice: null, // the device of the current or most recent attempt
  attempt: 0,       // bumped by every connect/disconnect request; see requestConnect
  fleetKey: null,   // what the rows were last built from; see renderFleet
  // The session state this file KNOWS is true and the last snapshot has not
  // caught up with -- because the daemon is busy doing the very thing it
  // would be reporting. Set when a connect or a disconnect is asked for, and
  // when the first step of an attempt starts; cleared by the first snapshot
  // that was requested after it (see localEpoch). null means "the snapshot is
  // the truth", which is the normal case and every case outside those windows.
  localState: null,
  // Bumped by every localState change. refresh() records it when it ASKS and
  // compares when it is ANSWERED: an answer to a question posed before the
  // last local transition is older than what we know, so it updates the
  // snapshot but must not clear the override.
  localEpoch: 0
};

var LOG_LIMIT = 500;      // matches backend.LOG_LIMIT
// Escaped rather than written literally. The server now declares
// `charset=utf-8` on this file, so a literal would be safe -- but these
// characters are load-bearing punctuation in every empty field, and an escape
// is legible in any editor, any diff and any terminal that is not.
var DASH = "\u2014";        // em dash: what a null reads as
var MIDDOT = " \u00b7 ";    // separator inside one field
var ARROW_DOWN = "\u2193";  // down arrow: the receive-rate label
var ARROW_UP = "\u2191";    // up arrow: the transmit-rate label

// -- tiny DOM helpers ---------------------------------------------------

function el(id) {
  return document.getElementById(id);
}

function node(tag, className, text) {
  var n = document.createElement(tag);
  if (className) { n.className = className; }
  if (text !== undefined && text !== null) { n.textContent = text; }
  return n;
}

/* Every value in a status or stats dict can be null -- an interface that has
 * not come up yet, a rate with no baseline to difference against. Rendering
 * "null" or an empty gap would both be lies; a dash is neither.
 *
 * Named orDash rather than the shorter, more obvious "value", which is a
 * name this file no longer dares use at top level: under pywebview, every
 * resolved bridge call declared a script-global `var value` of its own and
 * silently replaced anything here with that name, crashing render() with
 * "value is not a function" and no frame pointing at this file. The webview
 * is gone, so the hazard is too -- but the name stays descriptive, which it
 * should have been anyway. */
function orDash(v) {
  return (v === null || v === undefined || v === "") ? DASH : String(v);
}

function fact(label, v) {
  var wrap = document.createElement("div");
  wrap.appendChild(node("dt", null, label));
  wrap.appendChild(node("dd", null, orDash(v)));
  return wrap;
}

/* One label over however many values there are -- a <dl> is allowed several
 * <dd> per <dt>, and a route conflict installs one host route per LAN device
 * it knows about. An empty list is a dash, not a blank. */
function factList(label, values) {
  var wrap = document.createElement("div");
  wrap.appendChild(node("dt", null, label));
  if (!values || !values.length) {
    wrap.appendChild(node("dd", null, DASH));
    return wrap;
  }
  for (var i = 0; i < values.length; i++) {
    wrap.appendChild(node("dd", null, orDash(values[i])));
  }
  return wrap;
}

/* Four dotted decimal octets, and nothing else. Anchored, so a string with
 * anything before or after it -- a scheme, a prefix length, a trailing
 * command -- fails here rather than downstream. */
var IPV4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;

/* http://<the Ewon's VPN address>, or "" when there is nothing to open.
 *
 * The other copy of this rule is gateway_url() in catchfree/desktop/fleet.py,
 * which gets it from ipaddress.IPv4Address; this is the same judgement written
 * out, because the two front ends cannot import each other and the standing
 * risk of having two is that they drift. The leading-zero rejection below is
 * not pedantry: ipaddress refuses "010.0.0.1" and a bare regex would not, and
 * an agreement that only holds for the easy inputs is not an agreement.
 *
 * Everything that is not an address answers "" -- a hostname, an IPv6
 * literal, javascript:..., a string with a space in it, a non-string. The
 * result goes to a browser, so "no link" is the right answer whenever we
 * cannot be sure, and it is the default rather than the exception.
 *
 * Port 80 is implicit. That is eCatcher's own default; it reads the device's
 * real HTTP port only when firewall filtering is level 3 or higher, which
 * would cost an API call this client does not make.
 */
function gatewayUrl(status) {
  var gateway = status && status.gateway;
  if (typeof gateway !== "string") { return ""; }
  var octets = IPV4.exec(gateway);
  if (!octets) { return ""; }
  for (var i = 1; i <= 4; i++) {
    if (octets[i].length > 1 && octets[i].charAt(0) === "0") { return ""; }
    if (Number(octets[i]) > 255) { return ""; }
  }
  return "http://" + gateway;
}

/* A fact whose value opens something. createElement + textContent +
 * setAttribute, never innerHTML -- the rule tests/js/markup.test.js enforces.
 *
 * target=_blank so the device opens beside this UI rather than navigating away
 * from it, and rel="noopener noreferrer" because the page on the other end is
 * a box on a customer's site: noopener keeps it off window.opener, noreferrer
 * stops a Referer naming this loopback server reaching it. server.py already
 * sends Referrer-Policy: no-referrer and this file already strips ?t= out of
 * the address bar on load, so this is the third layer rather than the first --
 * which is the point. That surface does not get a second thing to get wrong.
 */
function factLink(label, value, url) {
  var wrap = document.createElement("div");
  wrap.appendChild(node("dt", null, label));
  var dd = node("dd", null, null);
  var link = node("a", null, value);
  link.setAttribute("href", url);
  link.setAttribute("target", "_blank");
  link.setAttribute("rel", "noopener noreferrer");
  dd.appendChild(link);
  wrap.appendChild(dd);
  return wrap;
}

/* The one way a refusal is written down, shared by the login panel and the
 * connection card. error is {code, message, hint}, any of which can be missing.
 * The sentence is the primary text; the fault code (if any) trails it in small
 * monospace, for searching, never as the headline; the hint (if any) sits on
 * its own line beneath.
 *
 * Built with createElement/textContent only. This is text a Talk2M fault
 * chose, on a page with a Python bridge one fetch away, and innerHTML here
 * would be an escalation path, not a formatting shortcut. */
function fillFault(box, error, fallback) {
  box.textContent = "";
  box.appendChild(node("span", null, (error && error.message) || fallback));
  if (error && error.code) {
    box.appendChild(document.createTextNode(" "));
    box.appendChild(node("span", "mono error-code", error.code));
  }
  if (error && error.hint) {
    box.appendChild(node("span", "error-hint", error.hint));
  }
}

// -- the bridge ---------------------------------------------------------

/* window.catchfree is bridge.py, one HTTP round trip away: every method below
 * POSTs to /api/<name> on the loopback server that served this page, and gets
 * that Bridge method's return value back as JSON. It is defined synchronously,
 * right here, so there is nothing to wait for and nothing to adopt -- unlike
 * the injected object this replaced, which arrived some time after the page
 * had already rendered.
 *
 * AUTHORISATION IS A REQUEST HEADER, and that is the entire CSRF defence.
 * The server mints a capability token per launch and opens the browser at
 * `/?t=<token>`; this file reads it once, strips it out of the address bar,
 * and sends it in TOKEN_HEADER on every call. A hostile page in another tab
 * cannot read the token, and cannot set a custom header without a CORS
 * preflight, which the server refuses. Nothing here may ever move that token
 * into a cookie or onto a URL: a browser attaches a cookie by itself, which
 * is precisely the ambient authority this design does not have. See
 * catchfree/web/server.py for the other half. */

var TOKEN_HEADER = "X-Catchfree-Token";
// sessionStorage, not localStorage and not a cookie: scoped to this tab and
// this origin, dropped when the tab closes, never attached to a request by
// the browser itself. It exists for exactly one case -- a reload. The token
// is stripped from the address bar the moment it is read, so without this
// F5 would leave the page unable to call anything.
var TOKEN_KEY = "catchfree.token";

var token = "";

function tokenFromUrl() {
  var search = (window.location && window.location.search) || "";
  var found = /[?&]t=([^&]*)/.exec(search);
  if (!found) { return ""; }
  try {
    return decodeURIComponent(found[1]);
  } catch (err) {
    return found[1];
  }
}

/* Takes ?t=... out of the address bar without reloading, so the token does
 * not linger in history, in a bookmark, or in a Referer. */
function stripToken() {
  var history = window.history;
  if (!history || typeof history.replaceState !== "function") { return; }
  var path = (window.location && window.location.pathname) || "/";
  try {
    history.replaceState(null, "", path);
  } catch (err) {
    // A browser that refuses (a sandboxed or opaque origin) is not a reason
    // to fail to start; the token is still only ever sent as a header.
  }
}

function rememberToken(value) {
  try {
    window.sessionStorage.setItem(TOKEN_KEY, value);
  } catch (err) {
    // Storage disabled or full: the current page still works, only a reload
    // would have to be re-opened from the printed URL.
  }
}

function recallToken() {
  try {
    return window.sessionStorage.getItem(TOKEN_KEY) || "";
  } catch (err) {
    return "";
  }
}

function acquireToken() {
  var fresh = tokenFromUrl();
  if (fresh) {
    rememberToken(fresh);
    stripToken();
    return fresh;
  }
  return recallToken();
}

/* One POST to the bridge. `params` are the Python method's own keyword
 * arguments -- the server checks them against a per-method allow-list, so a
 * name that is not in bridge.py's signature is a 400, never a TypeError.
 *
 * A password only ever travels in this body. Never a URL, never a query
 * string: those end up in history, in a Referer, and in any log anyone ever
 * adds. `credentials: "omit"` says the same thing from the other end -- this
 * request carries no cookie, because the design has none to carry. */
function call(method, params) {
  var headers = { "Content-Type": "application/json" };
  headers[TOKEN_HEADER] = token;
  return fetch("/api/" + method, {
    method: "POST",
    headers: headers,
    body: JSON.stringify(params || {}),
    credentials: "omit",
    cache: "no-store"
  }).then(function (response) {
    if (!response.ok) {
      // The status and nothing else: a body composed by something that
      // refused us is not text to hand on.
      throw new Error("catchfree: " + method + " refused (" + response.status + ")");
    }
    return response.json();
  });
}

/* The same method names, and the same shapes, the rest of this file already
 * calls. bridge.py is the contract; this object only carries it. */
window.catchfree = {
  snapshot: function () { return call("snapshot"); },
  steps: function () { return call("steps"); },
  status: function () { return call("status"); },
  stats: function () { return call("stats"); },
  fleet: function () { return call("fleet"); },
  logs: function (limit) { return call("logs", { limit: limit }); },
  connect: function (deviceId) { return call("connect", { device_id: deviceId }); },
  disconnect: function () { return call("disconnect"); },
  device_log: function (deviceId, limit) {
    return call("device_log", { device_id: deviceId, limit: limit });
  },
  add_device_log: function (deviceId, message, categories) {
    return call("add_device_log",
      { device_id: deviceId, message: message, categories: categories || [] });
  },
  log_categories: function () { return call("log_categories"); },
  login: function (account, user, password, smsCode, sendSms) {
    return call("login", {
      account: account, user: user, password: password,
      sms_code: smsCode || null, send_sms: Boolean(sendSms)
    });
  }
};

/* The ordered connect steps, from the bridge and only from the bridge: a
 * hand-copied list here silently drifts the next time session.STEPS changes.
 * bridge.py exposes them as their own method returning the list itself (it
 * is pure and cannot fail, so it has no ok/error envelope); a host that hangs
 * them off the snapshot instead is accepted too. */
function loadSteps(snapshot) {
  if (snapshot && Array.isArray(snapshot.steps)) {
    return Promise.resolve(snapshot.steps);
  }
  if (window.catchfree && typeof window.catchfree.steps === "function") {
    return Promise.resolve(window.catchfree.steps()).then(function (got) {
      return Array.isArray(got) ? got : [];
    });
  }
  return Promise.resolve([]);
}

/* Records a state transition this file learned about before the daemon could
 * be asked -- a click, or an Event off the push channel. Paints immediately:
 * the whole point is that nothing here waits on a round trip. */
function setLocalState(state) {
  ui.localState = state;
  ui.localEpoch++;
  render();
}

var snapshotPending = false;   // a snapshot() is outstanding
var snapshotQueued = false;    // something asked for one while it was

/* The authoritative read. One snapshot() -> one render(), and the ONLY thing
 * in this file that can undo a local state. It is a correction, never the
 * mechanism the connecting card depends on: see the module comment.
 *
 * COALESCED, never concurrent. This is called once per pushed Event, and
 * openvpn writes about ten lines a second during a connect -- while the
 * daemon, being inside connect(), answers none of them. Each call is a
 * blocking round trip on ServiceBackend's one socket and a fresh thread in
 * the HTTP server, so an unguarded connect parks a couple of hundred of
 * them waiting on a socket that is busy. At most one is in flight; a request
 * that arrives while one is outstanding is collapsed into a single follow-up
 * read that runs when it answers, which is what keeps the last word
 * authoritative rather than merely dropping the burst. */
function refresh() {
  if (snapshotPending) {
    snapshotQueued = true;
    return Promise.resolve();
  }
  snapshotPending = true;
  var epoch = ui.localEpoch;
  var reading = Promise.resolve(window.catchfree.snapshot()).then(function (snapshot) {
    ui.snapshot = snapshot;
    // Asked after the last local transition, so its answer is at least as new
    // as ours and supersedes it. Asked before, and it is a stale answer to a
    // question about a state we have since left -- keep the fleet and the
    // rest of it, keep the override too.
    if (epoch === ui.localEpoch) { ui.localState = null; }
    if (!ui.steps.length) {
      return loadSteps(snapshot).then(function (steps) {
        ui.steps = steps;
        render();
      });
    }
    render();
  });
  // The rejection still reaches the caller (attemptLogin and start() both
  // handle one); it just does not get to leave the guard latched.
  return reading.then(releaseRefresh, function (err) {
    releaseRefresh();
    throw err;
  });
}

function releaseRefresh() {
  snapshotPending = false;
  if (!snapshotQueued) { return; }
  snapshotQueued = false;
  // Nobody is waiting on this one -- it exists so the collapsed burst still
  // ends on a current snapshot -- so its failure is nobody's to report.
  refresh().catch(function () {});
}

// -- render -------------------------------------------------------------

/* Where the session is, as far as this window can tell. The snapshot is the
 * default and the truth; ui.localState is what we know on top of it while the
 * daemon is too busy answering to be asked. */
function sessionState(s) {
  return ui.localState || s.state;
}

function render() {
  var s = ui.snapshot;
  if (!s) { return; }
  document.body.dataset.state = sessionState(s);
  /* serviceOk false means the privileged helper is not answering: no fleet,
   * no tunnel, and nothing the login form could usefully do either.
   *
   * The main/login choice comes from s.loggedIn, NEVER from s.account: the
   * daemon is long-lived and outlives every client, so the normal case on
   * startup is a session this window did not start itself, for which account
   * and user are unknown (see bridge.py's snapshot() -- "account"/"user" for
   * why) even though a real session, and a real tunnel, exist. Picking the
   * surface from account used to mean exactly that normal case fell through
   * to the login screen, every time, for as long as this Bridge had not
   * personally called login(). loggedIn is bridge.py's own answer to "is
   * there a session", asked of the backend rather than inferred from what
   * this window happens to remember. */
  document.body.dataset.surface = !s.serviceOk ? "blocked" : (s.loggedIn ? "main" : "login");
  renderWho(s);
  renderDataMark(s);
  renderSkewBand(s);
  renderCard(s);
  renderFleet(s);
  renderLogs();
}

/* The topbar's account/user line -- or nothing, when neither is known.
 *
 * account and user are independent of loggedIn: a rediscovered session (the
 * daemon already had one going before this window opened -- see render()'s
 * own comment on the surface pick) is genuinely "logged in, identity
 * unknown" until a daemon protocol change adds a way to ask who it belongs
 * to (bridge.py's snapshot() records the gap next to "account"/"user").
 * orDash()'s dash is the right answer for a single unknown field sitting next
 * to known ones elsewhere in this file (the idle card's identity() line,
 * lower down, still uses it) -- but a permanent "— / —" at the very
 * top of a window that HAS a live session would read as a fact this window
 * knows and does not. Omitting the line is the honest one; #who carries no
 * text and stays hidden until at least one of the two is known, and shows
 * only the ones that are (never a lone " / " for the other). */
function renderWho(s) {
  var who = el("who");
  var known = [s.account, s.user].filter(function (v) { return v !== null && v !== undefined && v !== ""; });
  who.hidden = !known.length;
  who.textContent = known.join(" / ");
}

// -- is any of this real? ------------------------------------------------

/* The backend classes whose rows and counters came from Talk2M. Nothing else
 * on this list, and nothing off it is treated as real.
 *
 * Taken from bridge.snapshot()'s own "backendKind", which is
 * type(backend).__name__ in bridge.py -- never inferred from anything on this
 * page. ServiceBackend counts as real because the daemon behind it only ever
 * builds a DirectBackend: catchfreed has no --backend flag (see daemon.py's
 * main()), so a service session is always a Talk2M session.
 *
 * An UNRECOGNISED kind is marked as fake, on purpose. A warning over real
 * data is a nuisance; no warning over invented data is the failure this
 * marker exists to make impossible -- so a bridge that grows a new backend
 * class has to come here and say which of the two it is, and the default
 * while it has not is the safe one. */
var REAL_BACKEND_KINDS = ["DirectBackend", "ServiceBackend"];
// Escaped middle dot, like DASH/MIDDOT above.
var FAKE_DATA_LABEL = "Fake data \u00b7 not a real Talk2M session";

function isRealData(s) {
  return REAL_BACKEND_KINDS.indexOf((s && s.backendKind) || "") !== -1;
}

/* The topbar marker. Persistent and uncloseable by design: the devices below
 * it are inventions, every Connect button on them is inert, and the only way
 * to make this go away is to run against a real backend. */
function renderDataMark(s) {
  var mark = el("data-mark");
  var fake = !isRealData(s);
  mark.textContent = fake ? FAKE_DATA_LABEL : "";
  mark.hidden = !fake;
}

// -- is the service behind? ----------------------------------------------

/* The full-width band under the topbar. bridge.snapshot()'s own "skew" is
 * null when there is nothing to compare -- not a ServiceBackend (see
 * bridge.py's _skew(): DirectBackend and FakeBackend are always exactly this
 * build) or the daemon could not be reached, which is what "serviceOk" and
 * the blocked surface already cover -- and otherwise carries "stale" plus
 * the method/fleet-key names this client knows about that the daemon does
 * not.
 *
 * The sentence is composed here rather than showing skew.message verbatim:
 * that string is cli.py's own "warning: ...\n         support: ..." block
 * -- multi-line, indented for a terminal -- and this is a one-line band on a
 * page, the same reason FAKE_DATA_LABEL above is authored in this file
 * rather than sent from Python. Both sides agree on the FACT (bridge.py
 * decides what is missing); only the wording is duplicated, on purpose,
 * once per medium. */
function renderSkewBand(s) {
  var band = el("skew-band");
  var skew = s.skew;
  var stale = !!(skew && skew.stale);
  band.hidden = !stale;
  if (!stale) { band.textContent = ""; return; }

  /* A NEWER service is the one case where "reinstall it" is the wrong advice
   * -- from an older client that DOWNGRADES the daemon, and drops a tunnel
   * doing it. The direction is skew.relation, decided in service.py; this
   * used to say "older" unconditionally and so got this case backwards. */
  if (skew.relation === "newer") {
    band.textContent = "The catchfree service is version " + orDash(skew.daemonVersion) +
      ", NEWER than this client (" + orDash(skew.clientVersion) + "). Update the client" +
      " -- reinstalling the service from an older checkout would downgrade it.";
    return;
  }

  var missing = skew.missing || [];
  var detail;
  if (missing.length) {
    detail = "is older than this client and does not support: " + missing.join(", ") + ".";
  } else if (skew.relation === "older") {
    detail = "is older than this client: version " + orDash(skew.daemonVersion) +
      ", against " + orDash(skew.clientVersion) + ".";
  } else if (skew.buildDiffers) {
    /* Same version string, different bytes -- an edit that has not been
     * deployed. No direction to claim: a digest has no order. */
    detail = "is running a different build of catchfree than this client, though both" +
      " call themselves " + orDash(skew.clientVersion) +
      ". An edit that has not been deployed looks like this.";
  } else {
    detail = "is version " + orDash(skew.daemonVersion) + ", this client is " +
      orDash(skew.clientVersion) + ".";
  }
  band.textContent = "The catchfree service " + detail +
    " Reinstall and restart catchfreed to fix this (drops any tunnel it is holding).";
}

// -- the connection card -------------------------------------------------

/* The card is adaptive, and that is the layout decision this window turns on.
 * With ~280 customer sites the fleet is the front door when nothing is
 * connected, so an idle card COLLAPSES to a single line -- a hollow dot, "Not
 * connected", and who you are, dimmed -- and the search box directly beneath
 * it is what the eye lands on. In every other state the card EXPANDS and
 * becomes the headline; search stays reachable below but yields the space.
 *
 * Both shapes are the same two boxes: a one-line summary (.card-line) that is
 * always there, and a detail block (.card-more) that CSS collapses to zero
 * height whenever data-card is "idle". Those two boxes are created once and
 * reused on every render -- see cardShell() -- because a height transition
 * cannot run on an element that was just replaced. Only their contents are
 * rebuilt, which keeps the one-path-from-state-to-pixels rule intact.
 *
 * data-card is the single word the whole chrome colours itself from: it is set
 * here on the card and mirrored onto <body> for the topbar rail. It carries
 * the four session states plus two the state machine has no name for --
 * "conflict" (connected, but the Ewon's LAN collided with a network this
 * machine is already on, so catchfree routed by host instead) and "failed".
 */
function renderCard(s) {
  var card = el("card");
  var status = s.status || {};
  var kind = cardKind(s, status);
  // Before cardShell(), not after: emptying the boxes removes whatever had
  // the focus, and a browser answers that by moving focus to <body>. Read
  // afterwards, this is always null and the refocus below never happens.
  var focused = focusedAction();
  var shell = cardShell(card);

  /* Remembered while we are being told: by the time the failed card has to
   * name the device, the session has landed back in idle and status.device is
   * null again. Only the failed card reads it -- every other state takes the
   * device from the status it was handed, because a remembered name next to a
   * live tunnel would be a lie the moment the two disagreed. */
  if (status.device) { ui.lastDevice = status.device; }

  card.dataset.card = kind;
  document.body.dataset.card = kind;
  // Only in the idle kind, and only while a prompt is actually open: this is
  // read by style.css to keep the idle card's own detail box open for the
  // note form, overriding the collapse that box gets in every other idle
  // render (see the CSS rule right next to the plain idle one).
  if (kind === "idle" && ui.notePrompt) {
    card.dataset.notePrompt = "true";
  } else {
    delete card.dataset.notePrompt;
  }

  if (kind === "idle") {
    renderIdleCard(shell, s);
  } else if (kind === "connecting") {
    renderConnectingCard(shell, status);
  } else if (kind === "disconnecting") {
    renderDisconnectingCard(shell, status);
  } else if (kind === "failed") {
    renderFailedCard(shell);
  } else {
    renderConnectedCard(shell, status, kind === "conflict");
  }

  runClock(kind === "connected" || kind === "conflict");
  // The stats poll runs under exactly the same condition as the uptime
  // clock -- both are "a live tunnel is up" -- and both start/stop here,
  // the one place that condition is computed.
  runStatsPoll(kind === "connected" || kind === "conflict");
  refocusAction(card, focused);
}

/* "conflict" and "failed" are the two words data-card adds to session.State.
 * A conflict is a live tunnel, so it is amber rather than red: everything
 * works, one subnet went to host routes instead. A failure is only a failure
 * once the session has landed back in idle -- while it is still unwinding,
 * the state machine's own word for where it is is the truer one. */
function cardKind(s, status) {
  var state = sessionState(s);
  if (state === "idle") { return failure() ? "failed" : "idle"; }
  if (state === "connected" && status.conflict) { return "conflict"; }
  return state;
}

/* The two boxes every state is built from, made once and kept. line is the
 * summary row that is the whole card when it is collapsed; more is the detail
 * block CSS animates to nothing in the idle state. Both are returned emptied,
 * ready to be filled. */
function cardShell(card) {
  var line = card.querySelector(".card-line");
  var inner = card.querySelector(".card-more-inner");
  if (!line || !inner) {
    card.textContent = "";
    line = node("div", "card-line");
    var more = node("div", "card-more");
    inner = node("div", "card-more-inner");
    more.appendChild(inner);
    card.appendChild(line);
    card.appendChild(more);
  }
  line.textContent = "";
  inner.textContent = "";
  return { line: line, more: inner };
}

/* The summary line: a state dot (coloured by data-card in style.css, never
 * here), the headline, and one dim value out at the right edge. */
function cardLine(shell, headline, meta) {
  shell.line.appendChild(node("span", "dot"));
  shell.line.appendChild(node("span", "card-headline", headline));
  if (meta) { shell.line.appendChild(meta); }
}

function metaText(text, mono) {
  return node("span", mono ? "card-meta mono" : "card-meta", text);
}

// 1. idle -- and this is the one that has to be a single line, UNLESS a note
// prompt is open (see openNotePrompt/requestDisconnect): then the detail box
// that is normally collapsed to nothing carries the form instead.
function renderIdleCard(shell, s) {
  cardLine(shell, "Not connected", metaText(identity(s)));
  if (ui.notePrompt) {
    shell.more.appendChild(noteForm(ui.notePrompt));
  }
}

/* account · user · N devices: the answer to "am I looking at the right
 * account", which is the only thing worth carrying on a collapsed line. An
 * unknown count is a dash -- 0 devices is a real answer, and this is not it. */
function identity(s) {
  var count = s.deviceCount;
  var known = count !== null && count !== undefined;
  return [orDash(s.account), orDash(s.user),
          (known ? String(count) : DASH)
            + (Number(count) === 1 ? " device" : " devices")].join(MIDDOT);
}

// 2. connecting -- the staged checklist, and a way out of it.
/* status.device is null here whenever the card is running ahead of the
 * snapshot -- the daemon is inside connect() and has not been able to say
 * anything about the device yet. ui.lastDevice is the device the click was
 * for, which is the same answer, from the only other place that knows it. */
function renderConnectingCard(shell, status) {
  var progress = stepProgress();
  var device = status.device || ui.lastDevice;
  cardLine(shell, device && device.name ? "Connecting " + device.name : "Connecting",
           metaText(stepCount(progress), true));
  refusalNote(shell.more);
  shell.more.appendChild(stepList(progress));
  shell.more.appendChild(cardActions(cardButton("disconnect", "Cancel")));
}

/* Tearing down. Not one of the five, but the session has a fourth state and
 * a card that went blank for the second or two it takes would be a worse
 * answer than saying so. */
function renderDisconnectingCard(shell, status) {
  var device = status.device || ui.lastDevice;
  cardLine(shell, device && device.name ? "Disconnecting " + device.name : "Disconnecting", null);
  refusalNote(shell.more);
  shell.more.appendChild(connectionFacts(status, false));
}

// 3 and 4. connected, and connected-but-degraded.
function renderConnectedCard(shell, status, conflicted) {
  var device = status.device;
  cardLine(shell, device && device.name ? device.name : "Connected", uptimeMeta(status.since));
  refusalNote(shell.more);
  if (conflicted) {
    var said = routeMessage();
    if (said) {
      var note = node("p", "card-note", said);
      note.dataset.note = "warn";
      shell.more.appendChild(note);
    }
  }
  shell.more.appendChild(connectionFacts(status, conflicted));
  // The live statistics strip -- rates, totals, latency, uptime, sparklines.
  // display:none while it is empty (see .card-stats:empty), so it costs no
  // space before the first sample is in hand. Painted from lastStats rather
  // than left blank: renderCard() can run again for reasons that have
  // nothing to do with the stats poll (an unrelated event while connected),
  // and this box must not go dark for up to a second just because it was
  // rebuilt. runStatsPoll(), called after this by renderCard(), does the
  // one-time seed-and-paint from this render's own snapshot the moment the
  // card first becomes connected; every second after that is pollStats().
  var stats = node("div", "card-stats");
  stats.id = "card-stats";
  shell.more.appendChild(stats);
  paintStats(lastStats);
  shell.more.appendChild(cardActions(cardButton("disconnect", "Disconnect")));
}

/* The instrument readout. In the conflict case it also names the network that
 * overlapped and every host route installed in place of the subnet -- the
 * facts the backend reported, verbatim, next to the sentence it wrote about
 * them. routeMode is shown as the backend's own word ("hosts", "subnet",
 * "none") rather than translated: it is a field, and fields read as data. */
function connectionFacts(status, conflicted) {
  var facts = node("dl", "facts");
  // The Ewon's own web interface, when the address is one we can vouch for.
  // Plain text otherwise -- see gatewayUrl.
  var page = gatewayUrl(status);
  facts.appendChild(page ? factLink("Gateway", status.gateway, page)
                         : fact("Gateway", status.gateway));
  facts.appendChild(fact("Interface", status.ifname));
  facts.appendChild(fact("VPN address", status.vpnIp));
  facts.appendChild(factList("Routes", status.routes));
  if (conflicted) {
    facts.appendChild(fact("Overlaps", status.conflict));
    facts.appendChild(fact("Route mode", status.routeMode));
  }
  return facts;
}

// 5. failed.
function renderFailedCard(shell) {
  var fault = failure() || {};
  var device = ui.lastDevice;
  var progress = stepProgress();
  cardLine(shell, device && device.name ? "Could not connect " + device.name : "Connection failed",
           null);

  var box = node("p", "error");
  fillFault(box, fault, "The connection failed.");
  shell.more.appendChild(box);
  // Where it got to before it stopped: "Talk2M has not seen my tunnel yet" and
  // "the Ewon never answered" are different problems with the same red box.
  if (stepCount(progress) !== null) { shell.more.appendChild(stepList(progress)); }
  shell.more.appendChild(cardActions(retryButton(device)));
}

/* Retry goes back to the device the attempt was for. Disabled -- with the
 * reason on it -- under exactly the rule the fleet's own Connect button uses,
 * so the two can never disagree about whether a device is reachable. */
function retryButton(device) {
  var button = cardButton("retry", "Retry");
  var row = device ? findRow(device.id) : null;
  if (!row) {
    button.disabled = true;
    button.title = "Pick a device below to try again.";
  } else if (connectBlocked(row.status)) {
    button.disabled = true;
    button.title = connectReason(row);
  }
  return button;
}

/* A connect() or disconnect() that was refused outright answers with a fault
 * and pushes no Event at all, so there is nothing in the checklist to see. In
 * idle that refusal IS the failed card; in every other state it is this: the
 * same fault box, above whatever the card was already showing. */
function refusalNote(more) {
  if (!ui.lastError) { return; }
  var box = node("p", "error");
  fillFault(box, ui.lastError, "That did not work.");
  more.appendChild(box);
}

function cardActions(button) {
  var wrap = node("div", "card-actions");
  wrap.appendChild(button);
  return wrap;
}

function cardButton(action, label) {
  var button = node("button", null, label);
  button.type = "button";
  button.dataset.action = action;
  return button;
}

// -- the checklist -------------------------------------------------------

/* The ORDER and the MEMBERSHIP of the checklist come from ui.steps, which is
 * session.STEPS over the bridge. This is only the wording, and any step it
 * has no word for renders under its own id rather than disappearing -- so a
 * step added in Python shows up here the day it is added, unnamed but never
 * missing. */
var STEP_LABELS = {
  endpoint: "Endpoint chosen",
  tunnel: "Tunnel up",
  registered: "Talk2M sees the tunnel",
  device: "Device connected",
  route: "LAN routed"
};

// The dot is coloured, and colour alone is never a status: this is what a
// screen reader gets instead, one word per row.
var STEP_WORDS = {
  done: "done",
  active: "in progress",
  failed: "failed",
  pending: "pending"
};

/* The events belonging to the attempt in progress -- or to the one that just
 * failed. ui.logs is a rolling buffer of everything, several attempts deep,
 * so the slice starts at the last time the first step said "start". */
function attemptEvents() {
  var first = ui.steps[0];
  if (!first) { return []; }
  for (var i = ui.logs.length - 1; i >= 0; i--) {
    if (ui.logs[i].step === first && ui.logs[i].status === "start") {
      return ui.logs.slice(i);
    }
  }
  return [];
}

/* Where the sequence has got to, as {step: {state, message}}. Derived from the
 * event stream every time rather than accumulated as events arrive, so it is
 * the same answer whether they came in live or were replayed by logs() into a
 * window that opened halfway through. */
function stepProgress() {
  var progress = {};
  var events = attemptEvents();
  for (var i = 0; i < events.length; i++) {
    var evt = events[i];
    // "log" is openvpn's own stdout, which belongs in the log pane.
    if (evt.step === "log" || ui.steps.indexOf(evt.step) === -1) { continue; }
    progress[evt.step] = {
      state: evt.status === "ok" ? "done" : (evt.status === "fail" ? "failed" : "active"),
      message: evt.message
    };
  }
  return progress;
}

/* One row per step: the state dot, the label, and what that step actually
 * said. The message is the point of the whole element -- a connect takes 5 to
 * 20 seconds and can stall at any of the five, and "Waiting for Talk2M to see
 * the tunnel" for fifteen seconds is a different problem from "Connecting
 * Boulangerie Lambert" for fifteen seconds. Done steps keep their result
 * (the endpoint, the interface, the route), which is the same line the log
 * pane has, at a glance and without opening it. */
function stepList(progress) {
  var list = node("ol", "steps");
  for (var i = 0; i < ui.steps.length; i++) {
    var step = ui.steps[i];
    var at = progress[step] || null;
    var state = at ? at.state : "pending";
    var item = node("li", "step");
    item.dataset.step = state;
    item.appendChild(node("span", "dot"));
    item.appendChild(node("span", "step-label", STEP_LABELS[step] || step));
    var message = (at && at.message) || "";
    var said = node("span", "step-msg mono", message);
    if (message) { said.title = message; }   // truncated on screen; whole on hover
    item.appendChild(said);
    item.appendChild(node("span", "sr-only", STEP_WORDS[state] || state));
    list.appendChild(item);
  }
  return list;
}

/* "2 / 5" -- how far in, without inventing a progress bar for a sequence
 * whose steps take wildly different times. null when the attempt has left no
 * trace at all, which is how the failed card knows there is no list to draw. */
function stepCount(progress) {
  var done = 0;
  var seen = 0;
  for (var i = 0; i < ui.steps.length; i++) {
    var at = progress[ui.steps[i]];
    if (at) { seen++; }
    if (at && at.state === "done") { done++; }
  }
  return seen ? done + " / " + ui.steps.length : null;
}

/* The route step's own words for what it did about a conflict. The wording is
 * the backend's, never ours: vpn.plan_routes made the decision and session.py
 * wrote the sentence, and a second sentence composed here would be a second
 * source of truth for it. If the event is not in the buffer -- the window can
 * open long after the connect -- there is no sentence, and the facts below it
 * still name the overlapping network and every host route installed. */
function routeMessage() {
  var events = attemptEvents();
  for (var i = events.length - 1; i >= 0; i--) {
    if (events[i].step === "route" && events[i].status === "ok") { return events[i].message; }
  }
  return "";
}

// -- uptime --------------------------------------------------------------

function pad2(n) {
  return (n < 10 ? "0" : "") + n;
}

/* RECOMPUTED FROM since, never incremented. A counter ticked in JS drifts
 * against the clock, and after the laptop has slept and resumed it reports how
 * long this page has been awake rather than how old the tunnel is -- which is
 * exactly the moment someone is looking at it to decide whether the tunnel
 * survived. since is a Unix time in seconds, as time.time() gave it. */
function uptimeText(since) {
  if (since === null || since === undefined || since === "") { return DASH; }
  var seconds = Math.floor(Date.now() / 1000 - Number(since));
  if (isNaN(seconds)) { return DASH; }
  if (seconds < 0) { seconds = 0; }   // a clock that stepped backwards
  var hours = Math.floor(seconds / 3600);
  var minutes = Math.floor((seconds % 3600) / 60);
  if (hours) { return hours + ":" + pad2(minutes) + ":" + pad2(seconds % 60); }
  return minutes + ":" + pad2(seconds % 60);
}

function uptimeMeta(since) {
  var meta = node("span", "card-meta");
  meta.appendChild(node("span", "card-meta-label", "up"));
  meta.appendChild(document.createTextNode(" "));
  var cell = node("span", "mono", uptimeText(since));
  cell.id = "card-uptime";
  meta.appendChild(cell);
  return meta;
}

var uptimeTimer = null;

/* One second is the coarsest tick that still looks alive, and the cheapest
 * thing it could possibly do: write one string into one span. It does not
 * re-render the card (that would replace the button under someone's finger
 * once a second) and it does not ask the bridge for anything. */
function tickUptime() {
  var cell = el("card-uptime");
  var status = (ui.snapshot && ui.snapshot.status) || null;
  if (!cell || !status) { runClock(false); return; }
  cell.textContent = uptimeText(status.since);
}

function runClock(on) {
  if (on && uptimeTimer === null) {
    uptimeTimer = setInterval(tickUptime, 1000);
  } else if (!on && uptimeTimer !== null) {
    clearInterval(uptimeTimer);
    uptimeTimer = null;
  }
}

// -- live statistics -------------------------------------------------------

/* catchfree.stats() -> {ifname, rxBytes, txBytes, rxPackets, txPackets,
 * rxDropped, txDropped, rxRate, txRate, rtt, loss}. Every value can be null
 * -- stats.idle_stats()'s own shape, reused here as the safe fallback for a
 * poll that came back refused rather than as a genuine reading. rxRate/txRate
 * are null on the very first sample after connecting (a rate is a difference
 * between two counter reads, and there has only been one); rtt/loss are not
 * -- they come from a ping, which needs no baseline -- until ping itself is
 * unavailable or the probe fails, at which point they go null too. */
function nullStats() {
  return {
    ifname: null, rxBytes: null, txBytes: null, rxPackets: null, txPackets: null,
    rxDropped: null, txDropped: null, rxRate: null, txRate: null, rtt: null, loss: null
  };
}

var BYTE_UNITS = ["B", "KiB", "MiB", "GiB", "TiB"];

/* Mirrors cli.py's format_bytes() exactly -- same unit ladder, same rule
 * (the unit is chosen on the value already rounded to the one decimal place
 * actually printed, so 1048575 B reads "1023.999 KiB" -> "1024.0 KiB" -- a
 * magnitude that has already spilled into the next unit -- is never shown;
 * it becomes "1.0 MiB" instead). The one deliberate difference: a null is
 * DASH here, not the CLI's "-". Every other null in this file is an em dash;
 * the GUI and the CLI must agree on what "1.2 MiB" means, not on which glyph
 * marks its absence. */
function formatBytes(v) {
  if (v === null || v === undefined) { return DASH; }
  var scaled = Number(v);
  if (isNaN(scaled)) { return DASH; }
  for (var i = 0; i < BYTE_UNITS.length; i++) {
    var unit = BYTE_UNITS[i];
    if (unit === "TiB" || Math.round(scaled * 10) / 10 < 1024) {
      return unit === "B" ? Math.floor(scaled) + " B" : scaled.toFixed(1) + " " + unit;
    }
    scaled /= 1024;
  }
}

function formatRate(v) {
  return (v === null || v === undefined) ? DASH : formatBytes(v) + "/s";
}

function formatLatency(rtt) {
  return (rtt === null || rtt === undefined) ? DASH : rtt.toFixed(1) + " ms";
}

/* The one threshold in this file that is justified: --ok under 150 ms, --warn
 * under 400, --bad above. Advice, not a verdict -- a 4G-connected Ewon at
 * 300 ms is normal, which is exactly why the number stays visible next to the
 * colour rather than being replaced by a verdict word. null (no reading) gets
 * no colour at all -- an unmeasured latency is not "bad", it is unknown. */
function latencyLevel(rtt) {
  if (rtt === null || rtt === undefined) { return null; }
  if (rtt < 150) { return "ok"; }
  if (rtt < 400) { return "warn"; }
  return "bad";
}

/* Every colour a sparkline draws with has to be the same token the rest of
 * the chrome uses, in whichever theme is actually loaded -- a canvas has no
 * stylesheet of its own, so the only way to honour that is to read the
 * *computed* custom property off the real DOM at draw time, never to guess or
 * hardcode a hex. "currentColor" (a keyword, not a colour) is the fallback
 * for the one case that should never happen outside this test harness: a
 * document with no :root rules loaded at all. */
function cssVar(name, fallback) {
  if (typeof getComputedStyle !== "function") { return fallback || "currentColor"; }
  var read = getComputedStyle(document.documentElement).getPropertyValue(name);
  read = read && String(read).trim();
  return read || fallback || "currentColor";
}

var STATS_HISTORY = 60;     // samples per direction -- about a minute at 1 Hz

var statsTimer = null;
var statsGeneration = 0;    // bumped on every start/stop; guards a stats()
                             // reply that lands after polling has already
                             // moved on (stopped, or restarted for a new
                             // connection) from writing into this one's data
var statsHistory = { rx: [], tx: [] };   // ring buffers, oldest first
var lastStats = null;       // the most recent reading, or null before the first
var statsPending = false;   // a stats() is outstanding; see pollStats

function resetStatsHistory() {
  statsHistory.rx = [];
  statsHistory.tx = [];
}

function pushHistory(buffer, value) {
  // value can be null -- a gap the sparkline draws as a break in the line,
  // never as a dip to zero, which would be a lie about a rate nobody read.
  buffer.push(value === null || value === undefined ? null : value);
  if (buffer.length > STATS_HISTORY) { buffer.shift(); }
}

function recordSample(stats) {
  var s = stats || nullStats();
  pushHistory(statsHistory.rx, s.rxRate);
  pushHistory(statsHistory.tx, s.txRate);
}

/* One dt/dd row, coloured by latency's own threshold. Loss is appended only
 * when it is actually non-zero -- a reachable-but-perfect link has nothing to
 * say about loss, and printing "0.0%" next to every rtt would bury the one
 * time it matters under noise. */
function latencyFact(stats) {
  var wrap = document.createElement("div");
  wrap.appendChild(node("dt", null, "Latency"));
  var text = formatLatency(stats.rtt);
  if (stats.loss !== null && stats.loss !== undefined && stats.loss > 0) {
    text += MIDDOT + "loss " + stats.loss.toFixed(1) + "%";
  }
  var dd = node("dd", "stat-latency", text);
  var level = latencyLevel(stats.rtt);
  if (level) { dd.dataset.level = level; }
  wrap.appendChild(dd);
  return wrap;
}

/* Dropped packets: shown only when there actually are some, in --warn -- a
 * healthy tunnel has zero, every time, and a permanent "rx 0 / tx 0" line
 * would be exactly the kind of noise the rest of this card avoids. */
function droppedFact(stats) {
  var rx = stats.rxDropped || 0;
  var tx = stats.txDropped || 0;
  if (!rx && !tx) { return null; }
  var wrap = document.createElement("div");
  wrap.appendChild(node("dt", null, "Dropped"));
  wrap.appendChild(node("dd", "stat-dropped", "rx " + rx + MIDDOT + "tx " + tx));
  return wrap;
}

function peakOf(samples) {
  var max = null;
  for (var i = 0; i < samples.length; i++) {
    var v = samples[i];
    if (v !== null && v !== undefined && (max === null || v > max)) { max = v; }
  }
  return max;
}

/* devicePixelRatio-scaled so the line is crisp on a HiDPI screen: the canvas'
 * backing store is sized in device pixels, then scaled back down by the same
 * factor so drawing coordinates stay in ordinary CSS pixels. Auto-scaling y
 * axis -- the peak is whatever the current 60-sample window actually saw, not
 * a fixed ceiling -- with the peak labelled in the header next to it (spark-
 * peak), not on the canvas itself: a number set in the page's own type is
 * legible at any zoom; text baked into a bitmap is not. */
function drawSparkline(canvas, samples) {
  var rect = canvas.getBoundingClientRect();
  var cssWidth = Math.max(1, Math.round(rect.width || canvas.clientWidth || 0));
  var cssHeight = Math.max(1, Math.round(rect.height || canvas.clientHeight || 0));
  var dpr = window.devicePixelRatio || 1;
  canvas.width = cssWidth * dpr;
  canvas.height = cssHeight * dpr;
  var ctx = canvas.getContext && canvas.getContext("2d");
  if (!ctx) { return; }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, cssWidth, cssHeight);

  var max = 0;
  var any = false;
  for (var i = 0; i < samples.length; i++) {
    var sample = samples[i];
    if (sample === null || sample === undefined) { continue; }
    any = true;
    if (sample > max) { max = sample; }
  }
  if (!any) { return; }             // nothing sampled yet: a blank canvas, not a lie
  if (max <= 0) { max = 1; }        // every sample so far is exactly 0 B/s

  var pad = 2;
  var span = Math.max(1, STATS_HISTORY - 1);
  var stepX = (cssWidth - pad * 2) / span;
  var offset = STATS_HISTORY - samples.length;   // right-align: newest at the right edge

  ctx.lineWidth = 1.5;
  ctx.strokeStyle = cssVar("--text-dim");
  ctx.beginPath();
  var drawing = false;
  for (var j = 0; j < samples.length; j++) {
    var value = samples[j];
    var x = pad + (offset + j) * stepX;
    if (value === null || value === undefined) { drawing = false; continue; }
    var y = cssHeight - pad - (value / max) * (cssHeight - pad * 2);
    if (!drawing) { ctx.moveTo(x, y); drawing = true; } else { ctx.lineTo(x, y); }
  }
  ctx.stroke();
}

/* The label, the peak, and the canvas -- built and returned without being
 * drawn into yet. Sizing a canvas from getBoundingClientRect() only means
 * something once it is actually in the document, so the caller attaches the
 * box first and calls drawSparkline() after; see paintStats(). */
function sparklineBox(label, samples) {
  var box = node("div", "spark");
  var head = node("div", "spark-head");
  head.appendChild(node("span", "eyebrow", label));
  var peak = peakOf(samples);
  head.appendChild(node("span", "spark-peak mono", peak === null ? DASH : formatRate(peak)));
  box.appendChild(head);
  var canvas = document.createElement("canvas");
  canvas.className = "spark-canvas";
  box.appendChild(canvas);
  return { box: box, canvas: canvas };
}

/* The whole strip, repainted from scratch every time -- once a second from
 * the poll, and once more from any unrelated renderCard() in between (see
 * renderConnectedCard's own comment). Never called with a bare stats object
 * that skips a key: pollStats() and runStatsPoll() always pass nullStats()
 * instead of null for a reading that failed, so every field below can assume
 * the full shape and lean on orDash()/formatRate()/formatBytes() for nulls
 * rather than re-deriving "nothing here" state by hand.
 *
 * The two canvases are rebuilt every tick too, rather than kept and redrawn
 * in place -- deliberately: setting a canvas's width/height (drawSparkline's
 * own devicePixelRatio scaling) clears and reallocates its backing store
 * regardless of whether the value actually changed, so reuse would not have
 * avoided the one real cost here anyway. At ~220x36 CSS pixels, once a
 * second, that churn is immaterial -- nothing like the 280-row fleet table,
 * which is why renderFleet() earns a cache key and this does not. */
function paintStats(stats) {
  var container = el("card-stats");
  if (!container || !stats) { return; }
  container.textContent = "";

  var grid = node("dl", "facts stats-grid");
  grid.appendChild(fact(ARROW_DOWN + " rate", formatRate(stats.rxRate)));
  grid.appendChild(fact(ARROW_UP + " rate", formatRate(stats.txRate)));
  grid.appendChild(fact("Total in", formatBytes(stats.rxBytes)));
  grid.appendChild(fact("Total out", formatBytes(stats.txBytes)));
  grid.appendChild(latencyFact(stats));
  var status = (ui.snapshot && ui.snapshot.status) || {};
  grid.appendChild(fact("Uptime", uptimeText(status.since)));
  var dropped = droppedFact(stats);
  if (dropped) { grid.appendChild(dropped); }
  container.appendChild(grid);

  var row = node("div", "spark-row");
  var rx = sparklineBox(ARROW_DOWN + " " + STATS_HISTORY + "s", statsHistory.rx);
  var tx = sparklineBox(ARROW_UP + " " + STATS_HISTORY + "s", statsHistory.tx);
  row.appendChild(rx.box);
  row.appendChild(tx.box);
  container.appendChild(row);   // attached to #card-stats, in the document --
                                 // only now can the canvases measure themselves
  drawSparkline(rx.canvas, statsHistory.rx);
  drawSparkline(tx.canvas, statsHistory.tx);
}

/* The one poll in this app, and the only place anything here calls
 * catchfree.stats() outside of the one-time seed in runStatsPoll(). Guarded
 * by statsGeneration rather than by the timer handle: stopping the timer does
 * not cancel a stats() call already in flight, and without this guard that
 * reply could land after a disconnect (or a reconnect's fresh history) and
 * write a stale sample into a ring buffer that has already moved on. */
function pollStats() {
  if (!window.catchfree || typeof window.catchfree.stats !== "function") { return; }
  // One reading at a time. stats() is a blocking round trip that can take a
  // full second all by itself -- probe_rtt's ping waits that long on a
  // gateway that has gone quiet, which is exactly when someone is watching
  // this panel -- and a 1 Hz timer that fires regardless would queue a
  // request per second behind it, on the socket, forever. A skipped tick
  // costs one sample; an unbounded queue costs the window.
  if (statsPending) { return; }
  var generation = statsGeneration;
  statsPending = true;
  Promise.resolve(window.catchfree.stats()).then(function (result) {
    statsPending = false;
    if (generation !== statsGeneration) { return; }   // stopped or restarted meanwhile
    var stats = (result && result.ok) ? result.result : nullStats();
    lastStats = stats;
    recordSample(stats);
    paintStats(stats);
  }, function () {
    // Not a documented path (bridge.py answers with an envelope rather than
    // raising, and a refusal is an ok:false body, not a rejected fetch), but
    // a rejection that left the flag latched would stop the panel for good.
    statsPending = false;
  });
}

/* Starts or stops the 1 Hz poll, and ONLY the poll -- counters have no event
 * to push, so this is the one place in the app that asks instead of being
 * told. Called every render with the same "is a live tunnel up" condition
 * runClock() uses (see renderCard()), which is what makes both idempotent:
 * the guards below mean a render that keeps saying "still connected" is a
 * no-op here, so the timer can never be started twice, and a render that
 * says "not connected any more" always stops it -- on a clean disconnect, on
 * the tunnel dying on its own (a "connected" card losing its footing lands
 * back in "failed", which is not one of the two kinds this is called with),
 * and while tearing down (kind "disconnecting", likewise excluded). A failed
 * *connect* never starts this at all -- the card never reaches "connected"
 * kind on the way to "failed", so there is nothing here to stop. */
function runStatsPoll(on) {
  if (on) {
    if (statsTimer !== null) { return; }
    statsGeneration++;
    resetStatsHistory();
    // A reading left outstanding by the previous connection must not cost
    // this one its first tick; the generation bump above already makes that
    // reply, whenever it lands, unable to write into this connection's data.
    statsPending = false;
    // Seeded from this render's own snapshot rather than an extra stats()
    // round trip: bridge.snapshot() already reads the backend's stats as
    // part of building it, and for the very first render of a new
    // connection that IS the first sample -- the one with a real rtt but no
    // rate yet (see nullStats()'s own comment). Spending a second stats()
    // call here would just consume that same first sample a second time,
    // for no gain.
    var seed = (ui.snapshot && ui.snapshot.stats) || nullStats();
    lastStats = seed;
    recordSample(seed);
    paintStats(seed);
    statsTimer = setInterval(pollStats, 1000);
  } else if (statsTimer !== null) {
    clearInterval(statsTimer);
    statsTimer = null;
    statsGeneration++;
    resetStatsHistory();
    lastStats = null;
  }
}

// -- failures ------------------------------------------------------------

/* What went wrong, out of the two places it can arrive from. connect() and
 * disconnect() answer {ok:false, error:{code, message, hint}} -- the only
 * place the fault NAME exists. A "fail" Event carries a message and a detail
 * and no code, and is all there is when the tunnel dies on its own, long
 * after connect() returned. Either can be missing; both being missing means
 * nothing has failed. */
function failure() {
  var refusal = ui.lastError;
  var evt = ui.lastFail;
  if (!refusal && !evt) { return null; }
  return {
    code: (refusal && refusal.code) || "",
    message: (refusal && refusal.message) || (evt && evt.message) || "",
    hint: (refusal && refusal.hint) || (evt && evt.detail) || ""
  };
}

// -- focus ---------------------------------------------------------------

/* A card render replaces its own buttons, and during a connect that happens
 * for every line openvpn writes. Whoever had Cancel focused would lose it
 * several times a second, so the action under the focus is put back onto the
 * button that replaced it. */
function focusedAction() {
  var active = document.activeElement;
  if (!active || !active.closest || !active.closest("#card")) { return null; }
  return (active.dataset && active.dataset.action) || null;
}

function refocusAction(card, action) {
  if (!action) { return; }
  var again = card.querySelector('[data-action="' + action + '"]');
  if (again && !again.disabled && typeof again.focus === "function") { again.focus(); }
}

/* Name, description, serial, LAN IP, and whoever is holding the device --
 * the fields a person scanning 280 customer sites would type a fragment of,
 * and every one of them is a field the row actually SHOWS. That is the rule
 * this list follows: what is on screen can be searched for. vpnIp and status
 * are deliberately excluded: vpnIp is empty for 279 of 280 rows, and status
 * already has its own dot plus the accessible label built in rowLabel(). */
function matches(row, filter) {
  if (!filter) { return true; }
  var hay = [row.name, row.description, row.sn, row.lanIp, holderLabel(row)];
  for (var i = 0; i < hay.length; i++) {
    if (hay[i] && String(hay[i]).toLowerCase().indexOf(filter) !== -1) { return true; }
  }
  return false;
}

// -- who is holding a device, and what needs a security update -------------

/* connectedUsers, normalised to the holder shape every function below reads.
 *
 * Talk2M's own answer is a list of {id, name, isMe} (backend.py's _holder),
 * but a daemon whose fleet_rows() predates that sends bare user ids -- so an
 * element that is not an object is read as an id nobody has resolved a name
 * for, which is exactly what it is. `name` stays null when Talk2M could not
 * name the holder; it is never filled in with a guess. */
function holdersOf(row) {
  var raw = (row && row.connectedUsers) || [];
  var out = [];
  for (var i = 0; i < raw.length; i++) {
    var entry = raw[i];
    if (entry && typeof entry === "object") {
      out.push({ id: entry.id, name: entry.name || null, isMe: !!entry.isMe });
    } else {
      out.push({ id: entry, name: null, isMe: false });
    }
  }
  return out;
}

/* One holder, in the words the row shows.
 *
 * "your other session" is `isMe`, and isMe alone -- decided in backend.py by
 * comparing Talk2M user ids, never names, so this must not second-guess it.
 * It means this account's own user is connected from somewhere that is not
 * this window (eCatcher on another machine, the CLI, a second browser), and
 * connecting here would knock that session off just as surely as a
 * colleague's. An unresolved holder (name null -- User.getInfos is role-
 * gated, see backend._fetch_users) keeps its id and says so: never a blank,
 * never an invented name. */
function holderName(holder) {
  if (holder.isMe) { return "your other session"; }
  if (holder.name) { return holder.name; }
  if (holder.id === null || holder.id === undefined || holder.id === "") {
    return "another Talk2M user";
  }
  return "user " + holder.id;
}

/* Which of several holders a row talks about: ours if we are one of them,
 * otherwise the first Talk2M listed. Same rule as cli.py's format_holders(),
 * and in one place because the row's label and the expanded row's warning
 * must never name two different people for the same device. null when nobody
 * holds it. */
function headlineHolder(row) {
  var list = holdersOf(row);
  var headline = list.length ? list[0] : null;
  for (var i = 0; i < list.length; i++) {
    if (list[i].isMe) { return list[i]; }
  }
  return headline;
}

/* The one holder a row names, plus "+N" for any others -- again the rule
 * cli.py's format_holders() applies, so the two front ends can never
 * disagree about who is on a device. Ours wins the headline even when it is
 * not first: "you already have this open elsewhere" is the more actionable
 * fact. connectDevice is exclusive per Talk2M user, so more than one holder
 * is the unusual case and a count is enough for the rest; the expanded row
 * lists them all. null when nobody holds it. */
function holderLabel(row) {
  var headline = headlineHolder(row);
  if (!headline) { return null; }
  var extra = holdersOf(row).length - 1;
  var label = holderName(headline);
  return extra > 0 ? label + " +" + extra : label;
}

/* The sentence the expanded row shows before someone connects to a device
 * that is already open somewhere. Two cases, because they are two different
 * consequences: knocking a colleague off their session, or knocking yourself
 * off your own. Neither is a failure -- amber, never red (see .card-note). */
function holderNote(row) {
  var headline = headlineHolder(row);
  if (!headline) { return ""; }
  if (headline.isMe) {
    return "Your own Talk2M user is connected to this device in another session "
      + "right now. Connecting here will disconnect it.";
  }
  return holderName(headline) + " is connected to this device right now. "
    + "Connecting here will disconnect them.";
}

/* Whether Talk2M says this device has a security update waiting.
 *
 * Strictly the flag and nothing derived from it: `firmwareStatus` is null in
 * all three of its fields when nothing is known (backend._unknown_firmware_
 * status), and the whole key is absent from a daemon that predates it -- and
 * neither of those is "no update needed", which is why only an explicit true
 * ever raises the marker. */
function securityFlag(row) {
  var status = row && row.firmwareStatus;
  return !!(status && status.securityUpgradeAvailable);
}

/* Whether ANY row in the whole fleet has one -- the same shape (and the same
 * reasoning) as anyLastSeen() below: the marker column exists for the whole
 * table or not at all, decided fresh from the data on every render. A fleet
 * where nothing needs updating, or a daemon that never sends firmwareStatus,
 * gets no empty column standing there implying it might. */
function anySecurityFlag(rows) {
  for (var i = 0; i < rows.length; i++) {
    if (securityFlag(rows[i])) { return true; }
  }
  return false;
}

/* Version and what Talk2M says about it, in one field for the expanded row.
 * The version alone does not answer "does this need attention", and
 * statusText is HMS's own wording for that (see backend._fetch_firmware) --
 * never a sentence composed here. null when neither is known, which the
 * fact() helper renders as a dash. */
function firmwareText(row) {
  var status = (row && row.firmwareStatus) || {};
  var version = row.firmware || null;
  var said = status.statusText || null;
  if (!version && !said) { return null; }
  if (!said) { return version; }
  return version ? version + MIDDOT + said : said;
}

/* The device id of the tunnel THIS session holds, or null. The only correct
 * source of "which row is green" and "which row is the one Connected chip
 * always includes" -- never a row's own vpnIp (see fleetRow()'s own comment:
 * Talk2M fills that in for devices we have no tunnel to at all) and never
 * status.device alone without checking state, which stays populated for a
 * beat after a connect has already unwound (see renderCard()'s ui.lastDevice). */
function connectedDeviceId(s) {
  if (!s || s.state !== "connected") { return null; }
  return (s.status && s.status.device) ? s.status.device.id : null;
}

/* The four fleet chips. "Offline" is deliberately connectBlocked(): the chip
 * promises "cannot be reached now", and that is already the exact rule the
 * row's own Connect button refuses on -- offline (Talk2M cannot see it) and
 * disabled (Talk2M turned it off) both fail every connect attempt, so both
 * belong here. "waking" and "approval" are mid-transition, not unreachable,
 * and "unknown" is "we were not told", not "no" -- none of the three is a
 * claim this chip can honestly make, so they stay out of it and show only
 * under All. Nothing is ever invisible for it: All always includes them. */
function chipMatches(row, filterMode, connectedId) {
  if (filterMode === "online") { return row.status === "online"; }
  if (filterMode === "offline") { return connectBlocked(row.status); }
  if (filterMode === "connected") { return isHeldRow(row, connectedId); }
  return true;   // "all"
}

/* The Connected chip's own membership test: the device THIS session holds,
 * union whatever DeviceConnectionInfo.connectedUserIds says is held by
 * anyone at all. Never invented -- see heldByOther() below for the same rule
 * applied to what a row is allowed to SAY about it. */
function isHeldRow(row, connectedId) {
  if (connectedId != null && String(row.id) === String(connectedId)) { return true; }
  return !!(row.connectedUsers && row.connectedUsers.length);
}

/* True when this device is held by a session that is not THIS one -- never
 * the device this window itself has a tunnel to, and never guessed:
 * connectedUsers is Talk2M's own DeviceConnectionInfo field (see backend.py's
 * _connected_users()), and this is nothing more than "is it non-empty and not
 * ours". connectDevice is exclusive per Talk2M user, so this is the fact that
 * has to be said out loud before someone connects here and knocks that
 * session off.
 *
 * "Not this one" rather than "someone else": a holder can be our own Talk2M
 * user connected from somewhere else entirely -- eCatcher on a Windows
 * machine, the CLI, another browser -- and holderName() is what tells those
 * two apart in words. Reading isMe as "not really held" would be the more
 * dangerous mistake of the two: connecting anyway still drops that session. */
function heldByOther(row, connectedId) {
  if (connectedId != null && String(row.id) === String(connectedId)) { return false; }
  return !!(row.connectedUsers && row.connectedUsers.length);
}

/* Most-recent-first, unknown last. Stable (ES2019 guarantees Array#sort is),
 * so rows with no lastSeen -- or when sorting by name at all -- keep the
 * order they arrived in, which is already alphabetical: fleet_rows() sorts
 * by name server-side, and this never reorders anything unless asked to. */
function sortRows(rows, sortMode) {
  if (sortMode !== "lastSeen") { return rows; }
  var withTime = rows.map(function (row) {
    return { row: row, ms: row.lastSeen ? parseLastSeen(row.lastSeen) : null };
  });
  withTime.sort(function (a, b) {
    if (a.ms !== null && b.ms !== null) { return b.ms - a.ms; }
    if ((a.ms !== null) !== (b.ms !== null)) { return a.ms !== null ? -1 : 1; }
    return 0;
  });
  return withTime.map(function (entry) { return entry.row; });
}

/* The filtered, sorted view every render, keyboard move and the perf harness
 * all share -- one definition of "what's on screen right now", so a
 * selection index computed here can never disagree with what renderFleet()
 * drew. The chip and the search box combine (both apply), never replace one
 * another. */
function shownRows(s) {
  var rows = (s && s.fleet) || [];
  var connectedId = connectedDeviceId(s);
  var filtered = rows.filter(function (row) {
    return chipMatches(row, ui.fleetFilter, connectedId) && matches(row, ui.filter);
  });
  return sortRows(filtered, ui.fleetSort);
}

// -- last seen -------------------------------------------------------------

/* lastSeen is Talk2M's lastStatusDate, and it is not yet confirmed that HMS
 * populates it for every account (see the fleet section below, and
 * anyLastSeen()) -- so every function here treats a null/unparsable value as
 * "nothing to say", never as "unreachable" or "0s ago", both of which would be
 * claims this data does not support.
 *
 * Deliberately NOT cli.py's format_last_seen(): "45s"/"3m"/"4h"/"6d" is right
 * for a fixed-width table column in a terminal. This surface has room, so it
 * reads as a sentence fragment instead -- "3 minutes ago", "yesterday" -- and
 * past about two months a relative age stops being something anyone can
 * picture ("eleven weeks ago" means nothing; for a site that has been dark
 * that long, the actual date is what someone needs in order to go and ask
 * why), so it switches to an absolute date there. The two front ends
 * deliberately disagree on the WORDING; they must never disagree on the
 * VALUE, which is why both are built from the same lastSeen string and the
 * same "elapsed = now - seen" arithmetic. */

var LAST_SEEN_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                         "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/* Talk2M's dateTime.iso8601 carries no UTC offset, and protocol.py's
 * XML-RPC transport hands it on as a naive datetime -- backend.py's own
 * _last_seen() says so, and cli.py's format_last_seen() treats a tz-less
 * value as UTC rather than local time for exactly that reason. A browser's
 * Date parser does the opposite: an offset-less ISO string is parsed as
 * LOCAL time (ECMA-262's date-time production). Left alone, that is the same
 * instant described as two different ages depending which front end you are
 * looking at -- so a value with no trailing Z/offset gets one appended here
 * before it ever reaches Date.parse, forcing the same UTC reading cli.py
 * already gives it. A value that already carries an offset (every FakeBackend
 * row does; see backend.py's FAKE_DEVICES) is passed through untouched. */
function parseLastSeen(value) {
  if (!value) { return null; }
  var hasOffset = /(Z|[+-]\d{2}:?\d{2})$/i.test(value);
  var ms = Date.parse(hasOffset ? value : value + "Z");
  return isNaN(ms) ? null : ms;
}

function lastSeenPlural(n, unit) {
  return n + " " + unit + (n === 1 ? "" : "s") + " ago";
}

/* The relative-age ladder. Each fixed phrase ("a minute ago", "an hour ago",
 * "yesterday", "last week") IS the correct singular for its unit, sitting
 * exactly where its numeric neighbour would otherwise have said "1 X ago" --
 * elapsed can only reach a numeric tier ("N minutes ago" and the rest) once
 * it has passed 1.5 units, and Math.round of anything >= 1.5 is >= 2, so
 * those numeric branches never need the singular case in practice (verified
 * in tests/js/fleet.test.js). lastSeenPlural still spells it out correctly
 * regardless, rather than assuming that will always stay true. */
function lastSeenText(value, now) {
  var seenMs = parseLastSeen(value);
  if (seenMs === null) { return null; }
  var reference = (now === null || now === undefined) ? Date.now() : now;
  var elapsed = (reference - seenMs) / 1000;
  if (elapsed < 0) { elapsed = 0; }   // a clock that stepped backwards
  if (elapsed < 45) { return "just now"; }
  if (elapsed < 90) { return "a minute ago"; }
  if (elapsed < 60 * 60) { return lastSeenPlural(Math.round(elapsed / 60), "minute"); }
  if (elapsed < 90 * 60) { return "an hour ago"; }
  if (elapsed < 24 * 60 * 60) { return lastSeenPlural(Math.round(elapsed / 3600), "hour"); }
  if (elapsed < 48 * 60 * 60) { return "yesterday"; }
  if (elapsed < 7 * 24 * 60 * 60) { return lastSeenPlural(Math.round(elapsed / 86400), "day"); }
  if (elapsed < 14 * 24 * 60 * 60) { return "last week"; }
  if (elapsed < 8 * 7 * 24 * 60 * 60) { return lastSeenPlural(Math.round(elapsed / (7 * 86400)), "week"); }
  // Past ~8 weeks, a relative age is no longer something anyone can picture:
  // an absolute date instead, day+month within the current year ("12 Mar"),
  // month+year once it is not ("Mar 2026") -- read in UTC on both sides of
  // the comparison so the year boundary lands on the same instant it would in
  // cli.py, regardless of the machine's own timezone.
  var seen = new Date(seenMs);
  var ref = new Date(reference);
  return seen.getUTCFullYear() === ref.getUTCFullYear()
    ? seen.getUTCDate() + " " + LAST_SEEN_MONTHS[seen.getUTCMonth()]
    : LAST_SEEN_MONTHS[seen.getUTCMonth()] + " " + seen.getUTCFullYear();
}

/* text plus a title for the element that shows it -- the exact instant,
 * always, on hover, regardless of how coarse the relative wording is. The
 * ISO string itself is that instant; formatting it further would only be a
 * second place for the two to disagree. null (nothing to show) propagates,
 * never a dash from in here -- the fleet row decides what an absent value
 * looks like, the same way orDash() does for every other field. */
function lastSeenMeta(value, now) {
  var text = lastSeenText(value, now);
  return text === null ? null : { text: text, title: value };
}

/* Whether ANY row in the whole fleet -- not just what search/filters are
 * currently showing -- carries a lastSeen. Decided fresh from the data on
 * every render, never a flag set once at load: HMS has not yet confirmed this
 * account gets lastStatusDate populated at all, so the column and the sort
 * option both have to be able to appear or disappear the moment a real fleet
 * answers that question, in either direction. */
function anyLastSeen(rows) {
  for (var i = 0; i < rows.length; i++) {
    if (rows[i].lastSeen) { return true; }
  }
  return false;
}

// Talk2M has to reach the Ewon before a tunnel can open; an offline or
// disabled device fails that every time. Refusing here says so before the
// round trip, not after -- see the Connect button and its title below.
function connectBlocked(status) {
  return status === "offline" || status === "disabled";
}

function connectReason(row) {
  if (row.status === "offline") {
    return row.name + " is offline. Connecting would fail at Talk2M after a round trip.";
  }
  if (row.status === "disabled") {
    return row.name + " is disabled in Talk2M and cannot be reached.";
  }
  return "";
}

// backend.STATUS_NAMES, in the words a person (or a screen reader) would
// say rather than the wire enum. Used only for rowLabel below -- data-status,
// matches() and connectBlocked() all still compare the raw six values, so a
// wording change here can never change what the row does, only how it reads.
var STATUS_WORDS = {
  online: "online",
  offline: "offline",
  disabled: "disabled in Talk2M",
  waking: "waking up",
  approval: "waiting for approval",
  unknown: "status unknown"
};

function statusWord(status) {
  return STATUS_WORDS[status] || status;
}

// What a screen reader says for one row: the dot alone cannot carry status
// (three of the six values render as visually close greys on purpose -- see
// the .dot rules in style.css), so status has to be in here explicitly,
// spelled out in words, rather than assumed from colour or shape alone. Also
// doubles as the mouse tooltip -- one string, not two to keep in sync.
//
// opts.held, opts.security and opts.lastSeenText are read out too, not just
// shown as pixels (the .row-flag chip, the .row-attn marker and the .row-seen
// column): this string becomes the button's aria-label, which REPLACES its
// whole subtree for a screen reader, so anything only ever written as a child
// node's own textContent would go unheard. The marker in particular is a
// coloured shape and nothing else on screen -- without this line it would be
// silent, which is exactly the failure the .dot rules already avoid.
function rowLabel(row, opts) {
  opts = opts || {};
  var parts = [row.name, statusWord(row.status)];
  if (opts.held) { parts.push("in use by " + opts.held); }
  if (opts.security) { parts.push("security update available"); }
  if (opts.lastSeenText) { parts.push("last seen " + opts.lastSeenText); }
  if (row.sn) { parts.push(row.sn); }
  if (row.description) { parts.push(row.description); }
  return parts.join(MIDDOT);
}

// A dotted mask ("255.255.255.0") as a bit count (24). Defensive rather than
// exact: this only ever feeds a label, never a routing decision (that is
// vpn.py's job, in Python, against the real mask), so malformed input
// degrades to "no prefix" instead of throwing.
function maskPrefix(mask) {
  if (!mask) { return null; }
  var octets = String(mask).split(".");
  if (octets.length !== 4) { return null; }
  var bits = 0;
  for (var i = 0; i < 4; i++) {
    var n = Number(octets[i]);
    if (isNaN(n) || n < 0 || n > 255) { return null; }
    while (n) { bits += n & 1; n >>= 1; }
  }
  return bits;
}

// lanIp AND subnetMask, octet by octet -- the network the Ewon sits on, not
// the Ewon's own address on it. Same shape a route already takes (see
// vpn.py's planning).
function networkAddress(ip, mask) {
  if (!ip || !mask) { return null; }
  var ipParts = String(ip).split(".");
  var maskParts = String(mask).split(".");
  if (ipParts.length !== 4 || maskParts.length !== 4) { return null; }
  var out = [];
  for (var i = 0; i < 4; i++) {
    var a = Number(ipParts[i]);
    var b = Number(maskParts[i]);
    if (isNaN(a) || isNaN(b)) { return null; }
    out.push(a & b);
  }
  return out.join(".");
}

function subnetOf(row) {
  var network = networkAddress(row.lanIp, row.subnetMask);
  var prefix = maskPrefix(row.subnetMask);
  if (network === null || prefix === null) { return orDash(row.lanIp); }
  return network + "/" + prefix;
}

/* The pressed state on the filter/sort chips, and whether "Last seen" is even
 * offered -- cheap DOM writes done on every render regardless of the fleetKey
 * cache below, the same way el("fleet-count") already is: a handful of
 * buttons, not 280 rows, so there is nothing here worth gating. */
function renderFleetControls(seenAvailable) {
  var filterButtons = document.querySelectorAll(".fleet-filters button[data-filter]");
  Array.prototype.forEach.call(filterButtons, function (button) {
    button.setAttribute("aria-pressed", button.dataset.filter === ui.fleetFilter ? "true" : "false");
  });

  var lastSeenButton = el("sort-last-seen");
  lastSeenButton.hidden = !seenAvailable;

  var sortButtons = document.querySelectorAll(".fleet-sort button[data-sort]");
  Array.prototype.forEach.call(sortButtons, function (button) {
    button.setAttribute("aria-pressed", button.dataset.sort === ui.fleetSort ? "true" : "false");
  });
}

/* The fleet list: searchable, filterable by chip, sortable, one row
 * expandable at a time, a keyboard cursor independent of which row is
 * expanded. Rebuilding on every event would be wasteful during a connect (the
 * openvpn pump emits a line at a time), so the list is rebuilt only when
 * something it actually depends on changed -- the key covers the row set,
 * the search filter, the chip, the sort, both cursors, the connected device
 * (a row's vpnIp fills in once the tunnel is up, and the device id is
 * already set while it is still coming up, so the id alone would leave the
 * connected row unmarked), and which of the two OPTIONAL columns the data
 * supports: last seen (the sort option depends on it too) and the security
 * marker. Both change the table's column list, so a key that did not know
 * about them would leave the header and the rows describing a shape the
 * table no longer has. Rows are built in one pass into a DocumentFragment and
 * swapped in with a single textContent clear plus one append -- never 280
 * individual appendChild calls into a live list, which would force a layout
 * read between every one of them. */
function renderFleet(s) {
  var rows = s.fleet || [];
  var filter = ui.filter;
  var connectedId = connectedDeviceId(s);
  // Which columns this fleet earns. Decided from the WHOLE fleet, never from
  // what search and the chips happen to be showing: a column that came and
  // went as you typed would move every other column with it.
  var columns = { lastSeen: anyLastSeen(rows), attention: anySecurityFlag(rows) };
  // The data stopped supporting a sort that was already in effect (a fleet
  // re-fetch with no lastSeen at all any more) -- fall back rather than sort
  // by a column that is about to disappear out from under it.
  if (!columns.lastSeen && ui.fleetSort === "lastSeen") { ui.fleetSort = "name"; }
  var shown = shownRows(s);

  el("fleet-count").textContent =
    (filter || ui.fleetFilter !== "all") ? shown.length + " / " + rows.length : String(rows.length);
  el("fleet-empty").hidden = shown.length !== 0;
  renderFleetControls(columns.lastSeen);

  // A selection or an expanded row that just filtered off-screen (by search
  // OR by a chip -- shownRows() already combines both) points at nothing on
  // screen to scroll to or connect -- drop it rather than leave it a ghost
  // until it happens to reappear.
  if (ui.selected !== null && !shown.some(function (row) { return String(row.id) === String(ui.selected); })) {
    ui.selected = null;
  }
  if (ui.expanded !== null && !rows.some(function (row) { return String(row.id) === String(ui.expanded); })) {
    ui.expanded = null;
  }

  // The expanded row's own device-log entry, folded into the key: fetching
  // it (see loadDeviceLog) mutates ui.deviceLogs, not any of the fields
  // already above, and without this a "loading" -> "ok" transition would
  // never trigger a rebuild -- the row set, filter, sort and both cursors
  // are all unchanged by it.
  var expandedLog = ui.expanded !== null ? ui.deviceLogs[String(ui.expanded)] : null;
  var logSignature = expandedLog ? (expandedLog.status + ":" + expandedLog.lines.length) : "";
  var key = [rows.length, s.deviceCount, filter, ui.fleetFilter, ui.fleetSort,
             columns.lastSeen, columns.attention,
             ui.selected, ui.expanded, s.state, connectedId, logSignature,
             rows.length ? rows[0].id : "", rows.length ? rows[rows.length - 1].id : ""].join("|");
  if (key === ui.fleetKey) { return; }
  ui.fleetKey = key;

  var list = el("fleet-rows");
  list.classList.toggle("has-last-seen", columns.lastSeen);
  list.classList.toggle("has-attention", columns.attention);
  var frag = document.createDocumentFragment();
  // The column names, only when there are rows under them to name: over an
  // empty list (#fleet-empty's "No device matches.") a header would be
  // labelling nothing.
  if (shown.length) { frag.appendChild(fleetHead(columns)); }
  var selectedNode = null;
  for (var i = 0; i < shown.length; i++) {
    var item = fleetRow(shown[i], connectedId, columns);
    frag.appendChild(item);
    if (selectedNode === null && String(shown[i].id) === String(ui.selected)) {
      selectedNode = item;
    }
  }
  list.textContent = "";
  list.appendChild(frag);
  // block: "nearest" -- the least motion that still guarantees visibility:
  // a row already on screen does not jump to the top or bottom of it.
  if (selectedNode) { selectedNode.scrollIntoView({ block: "nearest" }); }
}

/* The column names. One <li> like any other row, laid out by the very same
 * tracks (see .rows in style.css), which is what makes it a ruler: if the
 * header and a row ever disagreed about where a column starts, the disagree-
 * ment would be visible instead of hiding in the middle of 280 rows.
 *
 * aria-hidden, and not a real table header: this is a visual label for a list
 * of buttons, and every row already carries the same fields spelled out in
 * its own aria-label (see rowLabel). Announcing the words a second time, out
 * of any structural relationship with the cells, would only add noise.
 *
 * Every column contributes a cell here too, including the two that have no
 * word for it -- the status dot and the security marker are self-evident and
 * would each need a paragraph, not a heading. A skipped cell would push the
 * header out of step with the rows below it. */
function fleetHead(columns) {
  var item = document.createElement("li");
  item.className = "rows-head";
  item.setAttribute("aria-hidden", "true");
  item.appendChild(node("span", "head-dot"));
  if (columns.attention) { item.appendChild(node("span", "head-attn")); }
  item.appendChild(node("span", "head-name eyebrow", "Name"));
  item.appendChild(node("span", "head-note eyebrow", "Description"));
  item.appendChild(node("span", "head-sn eyebrow", "Serial"));
  item.appendChild(node("span", "head-lan eyebrow", "LAN"));
  if (columns.lastSeen) { item.appendChild(node("span", "head-seen eyebrow", "Last seen")); }
  return item;
}

/* One row. The cell ORDER is the reading order the columns were chosen for:
 * state (the dot, and the security marker beside it), then identity in prose
 * (name, then whatever else there is to say about it), then the two fields
 * that are printed on the device and on the network (serial, lan), then when
 * it was last heard from. Prose on the left where it can take the space that
 * is left over, fixed-width data on the right where it lines up.
 *
 * Every cell a column exists for is ALWAYS appended, empty if it has nothing
 * to say -- a row that skipped one would slide every column after it into the
 * wrong track (display:none removes a grid item; see .rows in style.css). */
function fleetRow(row, connectedId, columns) {
  var item = document.createElement("li");
  var expanded = String(ui.expanded) === String(row.id);
  var selected = String(ui.selected) === String(row.id);
  var held = heldByOther(row, connectedId);
  var holder = held ? holderLabel(row) : null;
  var security = securityFlag(row);
  var seen = columns.lastSeen ? lastSeenMeta(row.lastSeen) : null;
  var label = rowLabel(row, { held: holder, security: security,
                              lastSeenText: seen ? seen.text : null });

  var button = node("button", "row");
  button.type = "button";
  button.dataset.id = row.id;
  button.dataset.status = row.status;
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-expanded", expanded ? "true" : "false");
  if (expanded) { button.setAttribute("aria-controls", "fleet-detail-" + row.id); }
  // aria-current, not aria-selected: this is a roving keyboard cursor over a
  // plain list of buttons, not an ARIA listbox with managed option focus.
  if (selected) { button.setAttribute("aria-current", "true"); }
  /* The green row means "this is the tunnel you are holding", so it is
   * decided by the session's own device, never by the row's vpnIp. vpnIp
   * comes from Talk2M's DeviceConnectionInfos and is filled in for plenty of
   * devices we are NOT connected to (see backend.fleet_rows), so keying off
   * it painted most of a real fleet green -- claiming hundreds of live
   * tunnels in a client whose whole job is to hold exactly one. The deleted
   * browser fixture only ever set vpnIp on connect, which is precisely why
   * this looked right until it met a real account. */
  if (connectedId != null && String(row.id) === String(connectedId)) {
    button.dataset.connected = "true";
  }

  button.appendChild(node("span", "dot"));
  // The marker itself is conditional; the cell is not (see the comment above,
  // and .row-attn in style.css). data-attn rather than a class, so the shape
  // and its colour are decided entirely in the stylesheet.
  if (columns.attention) {
    var attnCell = node("span", "row-attn");
    if (security) { attnCell.dataset.attn = "true"; }
    button.appendChild(attnCell);
  }
  button.appendChild(node("span", "row-name", row.name));

  /* Who has it, then what it is. Both are facts about this one row and both
   * are prose, so they share the cell the description already had -- and in
   * that order, because "connecting here disconnects Jan Peeters" changes
   * what you do next and "chaufferie" does not. The description is not
   * dropped for a held row, only pushed along: at a wide window both fit,
   * and at a narrow one the ellipsis eats the less urgent end first, which
   * is the whole reason this cell is allowed to truncate at all. */
  var noteCell = node("span", "row-note");
  if (holder) {
    noteCell.appendChild(node("span", "row-flag", "In use"));
    noteCell.appendChild(document.createTextNode(holder));
    if (row.description) {
      noteCell.appendChild(document.createTextNode(MIDDOT + row.description));
    }
  } else {
    noteCell.appendChild(document.createTextNode(row.description || ""));
  }
  button.appendChild(noteCell);

  button.appendChild(node("span", "row-sn mono", orDash(row.sn)));
  button.appendChild(node("span", "row-ip mono", subnetOf(row)));
  if (columns.lastSeen) {
    var seenCell = node("span", "row-seen mono", seen ? seen.text : DASH);
    if (seen) { seenCell.title = seen.title; }
    button.appendChild(seenCell);
  }
  item.appendChild(button);

  if (expanded) { item.appendChild(fleetDetail(row, held)); }
  return item;
}

function fleetDetail(row, held) {
  var wrap = document.createElement("div");
  wrap.className = "row-detail";
  wrap.id = "fleet-detail-" + row.id;
  wrap.setAttribute("role", "group");
  wrap.setAttribute("aria-label", row.name + " details");

  var facts = node("dl", "facts");
  facts.appendChild(fact("Description", row.description));
  facts.appendChild(fact("Serial", row.sn));
  // Firmware is here and not in the row: the version barely changes between
  // one login and the next, so it is not what anyone scans 280 rows for --
  // the one part of it that IS scanned, "does this need a security update",
  // is up in the row as its own marker. The rest belongs where you look once
  // you have found the site.
  facts.appendChild(fact("Firmware", firmwareText(row)));
  facts.appendChild(fact("LAN IP", row.lanIp));
  facts.appendChild(fact("Subnet mask", row.subnetMask));
  facts.appendChild(fact("VPN address", row.vpnIp));
  // Only when there is someone to name -- the same rule droppedFact() follows
  // on the connection card: a field that reads "—" on 279 rows out of 280
  // buries the one time it says something. The row above names the first
  // holder and counts the rest; this is where the rest are actually listed.
  var holders = holdersOf(row);
  if (holders.length) {
    facts.appendChild(factList("Held by", holders.map(holderName)));
  }
  wrap.appendChild(facts);

  // Same amber "needs attention, not broken" vocabulary as the card's own
  // route-conflict note (renderConnectedCard): nothing here is wrong, but
  // connectDevice is exclusive per Talk2M user and connecting from here would
  // disconnect whoever this is -- including us, when the holder is this
  // account's own user connected from somewhere that is not this window.
  if (held) {
    var note = node("p", "card-note", holderNote(row));
    note.dataset.note = "warn";
    wrap.appendChild(note);
  }

  wrap.appendChild(deviceLogPanel(row));

  var blocked = connectBlocked(row.status);
  var connect = node("button", "connect-btn", "Connect");
  connect.type = "button";
  connect.dataset.id = row.id;
  if (blocked) {
    connect.disabled = true;
    connect.title = connectReason(row);
  }
  wrap.appendChild(connect);
  return wrap;
}

// -- the per-device logbook -----------------------------------------------

/* Talk2M's own line grammar, per eCatcher's parser (PROTOCOL.md's "The
 * per-device logbook", read off decompiled code, not off the wire, but
 * matched against real entries from the user's own account): an ISO-8601
 * timestamp, a space, then everything else -- category, entity, message --
 * left exactly as sent. Only the leading timestamp is ever pulled out for
 * display; the rest is one field, unparsed, because a grammar built on an
 * unconfirmed format would silently mangle the one thing worth reading. A
 * line that does not match this shape is never dropped: deviceLogLine()
 * below falls back to rendering it whole. `s` (dotAll) so an embedded
 * newline in a person's own note -- real accounts have them -- stays inside
 * the captured message instead of stopping the match short. */
var LOG_LINE_TIMESTAMP =
  /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?) (.*)$/s;

/* One line, as a list item: a dim monospace timestamp plus the rest, or --
 * when the line does not match -- the raw text alone. textContent only, on
 * both branches: a log line is free text written by other people and by
 * Talk2M itself, on a page with a Python bridge one fetch away, so there is
 * no path from its content to a DOM node other than this one. */
function deviceLogLine(raw) {
  var item = node("li", "device-log-line");
  var text = typeof raw === "string" ? raw : String(raw);
  var match = LOG_LINE_TIMESTAMP.exec(text);
  if (match) {
    item.appendChild(node("span", "device-log-time mono", match[1]));
    item.appendChild(node("span", "device-log-text", match[2]));
  } else {
    item.appendChild(node("span", "device-log-text", text));
  }
  return item;
}

/* Fetches one device's logbook -- ONLY when its row is expanded, and never
 * for the rest of the fleet: with ~280 sites, doing this on every render
 * would turn one page load into 280 API calls. Cached in ui.deviceLogs so an
 * unrelated re-render while the row stays open (an unrelated event, a
 * snapshot poll) repaints from what is already in hand instead of asking
 * again; a fresh expand asks again, on the theory that "recent activity" is
 * worth refreshing rather than pinning to whatever the first look saw. */
function loadDeviceLog(deviceId) {
  var key = String(deviceId);
  ui.deviceLogs[key] = { status: "loading", lines: [], error: null };
  if (ui.snapshot) { renderFleet(ui.snapshot); }
  if (!window.catchfree || typeof window.catchfree.device_log !== "function") { return; }
  Promise.resolve(window.catchfree.device_log(deviceId)).then(function (result) {
    // The row could have been collapsed, or a different one expanded, while
    // this was in flight -- an answer that arrives after that must not
    // paint over whatever the fleet is showing now.
    if (String(ui.expanded) !== key) { return; }
    if (result && result.ok) {
      var lines = (result.result && result.result.lines) || [];
      ui.deviceLogs[key] = { status: lines.length ? "ok" : "empty", lines: lines, error: null };
    } else {
      // Role-gated, like most of this API (see backend.py): a refusal here
      // must not break the row, the fleet, or anything else -- it replaces
      // only this one panel.
      ui.deviceLogs[key] = { status: "refused", lines: [], error: (result && result.error) || null };
    }
    if (ui.snapshot) { renderFleet(ui.snapshot); }
  }, function () {
    if (String(ui.expanded) !== key) { return; }
    ui.deviceLogs[key] = {
      status: "refused", lines: [],
      error: { message: "Could not reach the catchfree service.", code: null, hint: "" }
    };
    if (ui.snapshot) { renderFleet(ui.snapshot); }
  });
}

/* The panel itself, inside the expanded row: three outcomes, shown
 * distinctly, plus the quiet "still asking" state in between --
 * loadDeviceLog() is what drives ui.deviceLogs from one to the next. */
function deviceLogPanel(row) {
  var wrap = node("div", "device-log");
  wrap.appendChild(node("p", "eyebrow", "Recent activity"));
  var entry = ui.deviceLogs[String(row.id)];
  if (!entry || entry.status === "loading") {
    wrap.appendChild(node("p", "device-log-status", "Loading\u2026"));
    return wrap;
  }
  if (entry.status === "refused") {
    var box = node("p", "error");
    fillFault(box, entry.error, "Could not read this device's log.");
    wrap.appendChild(box);
    return wrap;
  }
  if (!entry.lines.length) {
    wrap.appendChild(node("p", "device-log-status", "No entries yet."));
    return wrap;
  }
  var list = node("ul", "device-log-lines");
  /* Newest first. Talk2M hands the block back oldest-first, which reads well
   * as a story and badly in a panel that opens at its own top: what someone
   * expanding a row wants first is what happened at that site most recently.
   * Walked backwards rather than reversed() so the caller's array is left
   * alone -- it is the cached entry, and the next render reads it again. */
  for (var i = entry.lines.length - 1; i >= 0; i--) {
    list.appendChild(deviceLogLine(entry.lines[i]));
  }
  wrap.appendChild(list);
  return wrap;
}

function findRow(id) {
  var rows = (ui.snapshot && ui.snapshot.fleet) || [];
  for (var i = 0; i < rows.length; i++) {
    if (String(rows[i].id) === String(id)) { return rows[i]; }
  }
  return null;
}

/* One connect() round trip. Talk2M acts on real hardware, so this is the
 * only path that may call it -- never a bare row click, only the explicit
 * Connect button (or Enter on the keyboard-selected row, which calls this
 * too). The offline/disabled guard is checked again here even though the
 * button that reaches this is already disabled for those rows: Enter goes
 * through moveSelection's own state, not the button's disabled attribute. */
function requestConnect(id) {
  var row = findRow(id);
  if (row && connectBlocked(row.status)) { return Promise.resolve(); }
  if (!window.catchfree || typeof window.catchfree.connect !== "function") { return Promise.resolve(); }
  if (row) { ui.lastDevice = { id: row.id, name: row.name }; }
  // Starting a new attempt is "navigating away" from whatever the last
  // disconnect offered a note for -- an open prompt left over from a
  // previous device would otherwise sit here, unrelated to what is
  // happening now, until someone happened to notice it. Discarded, not
  // saved: the same rule Skip and Escape already apply.
  ui.notePrompt = null;
  var attempt = ++ui.attempt;
  // Before the call, not after it: connect() does not return for 5 to 20
  // seconds and takes the daemon's socket with it, so this is the last chance
  // to say anything until it does. The card shows the checklist from here on.
  setLocalState("connecting");
  return Promise.resolve(window.catchfree.connect(id)).then(function (result) {
    // A connect that was cancelled -- or superseded by another request -- has
    // already been answered by whatever came after it. Its refusal describes a
    // sequence nobody is waiting on any more, so it is not news.
    if (ui.attempt !== attempt) { return refresh(); }
    // The refusal is the only place the fault NAME exists: an Event carries a
    // message and a hint and never a code. The card reads it from here, and
    // for a connect refused before it began (no device, not logged in) it is
    // the only trace of the failure at all. See failure().
    ui.lastError = (result && !result.ok && result.error) ? result.error : null;
    return refresh();
  });
}

/* Cancel and Disconnect are the same call: ConnectSession.disconnect() tears
 * down whatever stage the sequence had reached. Like requestConnect, this only
 * ever runs from an explicit click -- it acts on real hardware. */
function requestDisconnect() {
  if (!window.catchfree || typeof window.catchfree.disconnect !== "function") { return Promise.resolve(); }
  // Captured BEFORE the teardown, exactly like cli.py's cmd_disconnect: once
  // disconnect() returns, the session is idle and status.device is gone, so
  // this is the only place left that still knows which device a note would
  // belong to. Read from the status the card is showing right now --
  // status.device, falling back to ui.lastDevice the same way the
  // connecting/disconnecting cards already do -- never guessed from the
  // fleet, which would risk naming the wrong site.
  var status = (ui.snapshot && ui.snapshot.status) || {};
  var disconnectedDevice = status.device || ui.lastDevice;
  ui.attempt++;
  // Same reason as requestConnect: the teardown holds the socket for a second
  // or two, and a Cancel/Disconnect that leaves the card unchanged for that
  // long reads as a button that did not work.
  setLocalState("disconnecting");
  return Promise.resolve(window.catchfree.disconnect()).then(function (result) {
    if (result && result.ok === false && result.error) {
      ui.lastError = result.error;
    } else {
      // Asked for and got: this is not a failure, and the card must land on
      // the collapsed idle line rather than on a red box nobody asked for.
      ui.lastError = null;
      ui.lastFail = null;
      // Only when disconnect() itself succeeded (see the branch above) AND
      // there was a device to name: never after a refusal, and never when
      // nothing was ever captured at all -- a failed disconnect must not
      // also look like a missed opportunity to leave a note.
      if (disconnectedDevice && disconnectedDevice.id !== null && disconnectedDevice.id !== undefined) {
        openNotePrompt(disconnectedDevice);
      }
    }
    return refresh();
  });
}

// -- the disconnect note --------------------------------------------------

/* Offered once, on the idle card, right after requestDisconnect() actually
 * tears a tunnel down -- never auto-filled: eCatcher's own prompt, and the
 * reason this exists at all, is that a note is something a PERSON wrote,
 * never a default line ("session ended") this file would be inventing on
 * their behalf. */
function openNotePrompt(device) {
  ui.notePrompt = {
    device: { id: device.id, name: device.name || "" },
    message: "",
    category: "",
    categories: ui.noteCategories || [],
    pending: false,
    error: null
  };
  render();
  if (ui.noteCategories !== null) { return; }   // already known, or already asked once
  if (!window.catchfree || typeof window.catchfree.log_categories !== "function") { return; }
  var opened = ui.notePrompt;
  Promise.resolve(window.catchfree.log_categories()).then(function (result) {
    if (!(result && result.ok)) { return; }   // the account's own list is a nicety, never invented
    ui.noteCategories = result.categories || [];
    if (ui.notePrompt === opened) {
      opened.categories = ui.noteCategories;
      render();
    }
  }, function () { /* a form with no category offered is still a usable one */ });
}

/* Save writes ui.notePrompt.message to Talk2M's own logbook for the device
 * it was opened for -- the only write this front end makes. Inert while the
 * message is blank, checked again here and not just trusted to the button's
 * own disabled attribute (see wire()'s delegated click handler, which is
 * exactly the defence-in-depth cardButton()/requestConnect() already apply
 * to the offline/disabled guard). A failure here must read as exactly that,
 * never as a failed disconnect -- the tunnel is already down by the time
 * this can even run -- and the typed text is never discarded: it stays in
 * ui.notePrompt.message and is what the next Save click, or the retry it
 * effectively is, sends again. */
function saveNote() {
  var prompt = ui.notePrompt;
  if (!prompt || prompt.pending) { return; }
  var message = prompt.message.trim();
  if (!message) { return; }
  if (!window.catchfree || typeof window.catchfree.add_device_log !== "function") { return; }
  prompt.pending = true;
  prompt.error = null;
  render();
  var categories = prompt.category ? [prompt.category] : [];
  return Promise.resolve(window.catchfree.add_device_log(prompt.device.id, message, categories))
    .then(function (result) {
      // Skipped, or a later disconnect already replaced this prompt, while
      // the write was in flight: nothing left here to update.
      if (ui.notePrompt !== prompt) { return; }
      prompt.pending = false;
      if (result && result.ok && result.result && result.result.written) {
        ui.notePrompt = null;
      } else if (result && result.ok) {
        // written: false -- bridge.py's own answer for a message it decided
        // was blank after all. Save was inert for that case; reaching this
        // means it happened anyway, and the text is kept exactly like any
        // other failure to write.
        prompt.error = { message: "The message was empty.", code: null, hint: "" };
      } else {
        prompt.error = (result && result.error) || { message: "Could not save the note.", code: null, hint: "" };
      }
      render();
    }, function () {
      if (ui.notePrompt !== prompt) { return; }
      prompt.pending = false;
      prompt.error = { message: "Could not reach the catchfree service.", code: null, hint: "" };
      render();
    });
}

/* Skip, and Escape (see wire()'s keydown handler), do exactly this: nothing
 * is sent, and the draft is gone. Effortless, on purpose -- see the module's
 * own note on why Skip is the easy action and Save the deliberate one. */
function skipNote() {
  ui.notePrompt = null;
  render();
}

/* The form itself: a message, the account's own categories (never a
 * hardcoded list -- see openNotePrompt), and the one sentence that matters
 * more than anything else on it -- there is no way to edit or delete this
 * afterwards. Built fresh every render from ui.notePrompt, the same rule
 * every other control on this card already follows. */
function noteForm(prompt) {
  var wrap = node("div", "note-prompt");
  var deviceName = prompt.device.name || "this device";

  wrap.appendChild(node("p", "eyebrow", "Leave a note for " + deviceName + "?"));

  var textarea = document.createElement("textarea");
  textarea.name = "note-message";
  textarea.placeholder = "What happened at this site\u2026";
  textarea.rows = 3;
  textarea.value = prompt.message;
  textarea.disabled = prompt.pending;
  wrap.appendChild(textarea);

  if (prompt.categories.length) {
    var label = document.createElement("label");
    label.appendChild(document.createTextNode("Category"));
    var select = document.createElement("select");
    select.name = "note-category";
    select.disabled = prompt.pending;
    var blank = document.createElement("option");
    blank.value = "";
    blank.textContent = "No category";
    select.appendChild(blank);
    for (var i = 0; i < prompt.categories.length; i++) {
      var opt = document.createElement("option");
      opt.value = prompt.categories[i];
      opt.textContent = prompt.categories[i];
      select.appendChild(opt);
    }
    select.value = prompt.category || "";
    label.appendChild(select);
    wrap.appendChild(label);
  }

  if (prompt.error) {
    var box = node("p", "error");
    fillFault(box, prompt.error, "Could not save the note.");
    wrap.appendChild(box);
  }

  // Quiet, but plain, and closest to the button it governs: Save is the
  // deliberate action precisely because this is true.
  wrap.appendChild(node("p", "note-warning",
    "Saved to " + deviceName + "\u2019s permanent Talk2M log, visible to everyone on the "
    + "account. There is no way to edit or delete it afterwards."));

  var actions = node("div", "card-actions");
  var save = node("button", null, prompt.pending ? "Saving\u2026" : "Save");
  save.type = "button";
  save.dataset.noteAction = "save";
  save.disabled = prompt.pending || !prompt.message.trim();
  actions.appendChild(save);

  var skip = node("button", null, "Skip");
  skip.type = "button";
  skip.dataset.noteAction = "skip";
  skip.disabled = prompt.pending;
  actions.appendChild(skip);

  wrap.appendChild(actions);
  return wrap;
}

function requestRetry() {
  var device = ui.lastDevice;
  if (!device || device.id === null || device.id === undefined) { return Promise.resolve(); }
  return requestConnect(device.id);
}

/* Up/Down: moves ui.selected by one row within the currently filtered list.
 * Starting from no selection, Down lands on the first row and Up on the
 * last -- the same "wherever you'd naturally start reading" rule a person
 * hitting the arrow key with nothing selected would expect. Clamped, not
 * wrapped, at either end. */
function moveSelection(delta) {
  var rows = shownRows(ui.snapshot);
  if (!rows.length) { return; }
  var index = -1;
  if (ui.selected !== null) {
    for (var i = 0; i < rows.length; i++) {
      if (String(rows[i].id) === String(ui.selected)) { index = i; break; }
    }
  }
  var next = index === -1 ? (delta > 0 ? 0 : rows.length - 1) : index + delta;
  if (next < 0) { next = 0; }
  if (next > rows.length - 1) { next = rows.length - 1; }
  ui.selected = rows[next].id;
  renderFleet(ui.snapshot);
}

/* The search box's own filter, factored out so the "input" listener below
 * and the performance harness's window.__setFilter share one definition. */
function setFilter(raw) {
  ui.filter = String(raw || "").trim().toLowerCase();
  if (ui.snapshot) { renderFleet(ui.snapshot); }
}

// Test/perf hook only. Mirrors the search box's own "input" handler exactly
// (see setFilter above and wire()'s listener) so a harness -- or a human at
// the console -- can drive the filter without simulating a keystroke event.
// Nothing in this file calls it.
window.__setFilter = setFilter;

/* An Event is (step, status, message, detail) and carries no source field on
 * the wire -- session.Event's own docstring says so: step is "one of STEPS,
 * or 'log'". That leaves exactly two honest groupings, not three. "log" is
 * openvpn's own stdout, forwarded verbatim by ConnectSession._start_pump;
 * everything else is ConnectSession narrating its own state machine. A Talk2M
 * API call is not a distinct event at all -- it happens INSIDE a step (see
 * endpoint/tunnel/registered/device/route in session.py's _connect) -- so
 * there is no third source in the data for an "API" chip to filter, and the
 * log-filters buttons in index.html name only these two plus "All". Do not
 * add a third bucket here without a real field to back it: a chip that
 * silently matches nothing is worse than no chip. */
function sourceOf(step) {
  return step === "log" ? "openvpn" : "session";
}

function renderLogs() {
  var body = el("log-body");
  /* NEWEST FIRST, the same order the device log above uses and the same order
   * the Qt window uses for this very data. It read oldest-first here and
   * newest-first there, which is one set of lines with two shapes depending on
   * which front end you opened.
   *
   * Follow the newest only for a reader who is already at it. Yanking someone
   * back mid-connect, while they are reading the line that just scrolled past,
   * is the one thing a log pane must not do -- and this pane re-renders on
   * every event, which is about ten times a second while openvpn is talking.
   *
   * Anchored on the BOTTOM, not the top: newest-first means an arriving line
   * is PREPENDED, so every offset below it shifts by a line's height while the
   * distance to the end does not move. The old lines are the ones that stay
   * put, so they are what a scroll position should be measured against. */
  var following = body.scrollTop < 24;
  var fromBottom = body.scrollHeight - body.scrollTop;
  var frag = document.createDocumentFragment();
  for (var i = ui.logs.length - 1; i >= 0; i--) {
    var evt = ui.logs[i];
    if (ui.logSource !== "all" && sourceOf(evt.step) !== ui.logSource) { continue; }
    var line = node("span", "log-line", logLine(evt));
    line.dataset.status = evt.status;
    line.dataset.source = sourceOf(evt.step);
    frag.appendChild(line);
  }
  body.textContent = "";
  body.appendChild(frag);
  body.scrollTop = following ? 0 : Math.max(0, body.scrollHeight - fromBottom);
}

function logLine(evt) {
  var head = evt.step === "log" ? "" : evt.step + "  ";
  var tail = evt.detail ? "  (" + evt.detail + ")" : "";
  return head + evt.message + tail;
}

/* The Copy button's payload: a paste-ready bug report built only from
 * ui.snapshot and ui.logs -- the app name (a literal, matching the wordmark),
 * the backend kind and state (bridge.snapshot()'s own "backendKind"/"state",
 * never guessed here), and exactly the lines the filter buttons currently
 * show (mirrors renderLogs()'s own filter, not the whole buffer).
 *
 * Deliberately does NOT read anything from the DOM -- not #log-body's
 * rendered text, and above all not #login-form, which is the one place the
 * password actually lives on this page. The daemon's rpc.scrub already keeps
 * a credential or the OpenVPN private key out of every Event that reaches
 * ui.logs in the first place; this function's job is only to not reintroduce
 * one from somewhere else. */
function logReport() {
  var s = ui.snapshot || {};
  var lines = [
    "catchfree",
    "backend " + orDash(s.backendKind) + MIDDOT + "state " + orDash(s.state)
  ];
  for (var i = 0; i < ui.logs.length; i++) {
    var evt = ui.logs[i];
    if (ui.logSource !== "all" && sourceOf(evt.step) !== ui.logSource) { continue; }
    lines.push(logLine(evt));
  }
  return lines.join("\n");
}

// -- login ---------------------------------------------------------------

/* bridge.Bridge.login() answers one of three shapes -- see its own docstring:
 *   {ok: true, rows, userId, account, user}
 *   {ok: false, error: {code, message, hint}}
 *   {ok: false, twoStep: {...}, error: null}
 * "error" is always present on an ok:false response, deliberately null in the
 * twoStep case, so this file can always branch on `result.twoStep` first and
 * fall through to `result.error` without ever dereferencing an absent key. */

var LOGIN_LABEL = "Log in";
// "\u2026" rather than a literal ellipsis: escaped like DASH/MIDDOT above.
var LOGIN_BUSY_LABEL = "Logging in\u2026";

var login = {
  pending: false   // true for the life of one outstanding login() call
};

/* Disables both buttons that can start a call -- submit and "Send a code" --
 * for as long as one is outstanding. `login.pending` is checked again at the
 * top of attemptLogin(), so a submit that reaches the handler despite a
 * disabled button (Enter, in some engines, can still fire "submit") is still
 * a no-op: it is impossible to have two login() calls in flight together. */
function setLoginBusy(busy) {
  login.pending = busy;
  el("login-submit").disabled = busy;
  el("login-submit").textContent = busy ? LOGIN_BUSY_LABEL : LOGIN_LABEL;
  el("send-sms").disabled = busy;
}

/* error is {code, message, hint} (any of the three can be missing or falsy),
 * or null/undefined to clear the box. Shares fillFault with the connection
 * card: a refused login and a refused connect are the same shape and deserve
 * the same reading. */
function showLoginError(error) {
  var box = el("login-error");
  box.textContent = "";
  if (!error) {
    box.hidden = true;
    return;
  }
  fillFault(box, error, "Login failed.");
  box.hidden = false;
}

/* twoStep is bridge.login()'s "twoStep" payload -- possibly {} (Bridge.login
 * sends "result.two_step or {}"), so every field is read defensively.
 * primaryPhoneNumberTail, remainingAttemptCount and isWrongTwoStepAuthentic-
 * ationCode can each be absent; this degrades to a plain sentence rather than
 * printing "undefined" or "null" into a field a person has to read. Pass
 * null/undefined to hide the fieldset again. */
function showTwoStep(twoStep) {
  var fieldset = el("two-step");
  if (!twoStep) {
    fieldset.hidden = true;
    el("two-step-hint").textContent = "";
    return;
  }
  var parts = [];
  parts.push(twoStep.primaryPhoneNumberTail
    ? "the number ending " + twoStep.primaryPhoneNumberTail
    : "your phone on file");
  if (twoStep.remainingAttemptCount !== null && twoStep.remainingAttemptCount !== undefined) {
    var n = twoStep.remainingAttemptCount;
    parts.push(n + (n === 1 ? " attempt" : " attempts") + " left");
  }
  var sentence = (twoStep.isWrongTwoStepAuthenticationCode ? "That code was wrong. " : "")
    + "Enter the code sent to " + parts.join(", ") + ".";
  el("two-step-hint").textContent = sentence;
  fieldset.hidden = false;
}

/* One login() round trip, applied to the form and the two panels above.
 * smsCode is whatever the code field holds (or null); sendSms asks Talk2M to
 * actually deliver a fresh code, mirroring cli.py's own --send-sms flag.
 * Never logs, never puts the password anywhere but the request itself:
 * `account`, `user` and `password` live only in these three local variables
 * and the arguments to window.catchfree.login. */
function attemptLogin(smsCode, sendSms) {
  if (login.pending) { return Promise.resolve(); }
  var form = el("login-form");
  var account = form.elements.account.value.trim();
  var user = form.elements.user.value.trim();
  var password = form.elements.password.value;
  setLoginBusy(true);
  showLoginError(null);
  return Promise.resolve(window.catchfree.login(account, user, password, smsCode || null, Boolean(sendSms)))
    .then(function (result) {
      setLoginBusy(false);
      if (result && result.ok) {
        showTwoStep(null);
        form.elements.password.value = "";
        form.elements.smsCode.value = "";
        // The login itself already succeeded -- the form is cleared and the
        // button is re-enabled above, regardless of what happens next. The
        // shared .catch() below exists for window.catchfree.login rejecting
        // outright (see its own comment); it must not also catch a refresh()
        // that fails only because the very next snapshot() call had trouble,
        // or a successful login would be reported to the user as a failed
        // one. Swallow it here instead: whatever asks for a snapshot next
        // (a click, an Event, blocked-retry) will pick it up.
        return refresh().catch(function () {});
      }
      if (result && result.twoStep) {
        showTwoStep(result.twoStep);
        return undefined;
      }
      // A hard error -- as opposed to twoStep -- means the attempt was
      // refused before 2FA even came into it (bad credentials, a locked
      // account, ...): backend.py's own DirectBackend.login raises instead
      // of returning a two_step_required LoginResult whenever that happens.
      // A code prompt left over from an earlier attempt would misdescribe
      // that state, so it closes here too.
      showTwoStep(null);
      showLoginError(result && result.error);
      return undefined;
    })
    .catch(function () {
      // window.catchfree.login rejecting outright, rather than answering with
      // one of its three shapes, means the request itself did not get through
      // -- the server refused it, or is gone. bridge.py never raises across
      // the wire. Either way a rejected promise here must still leave the
      // form usable, not stuck disabled forever.
      setLoginBusy(false);
      showLoginError({ message: "Could not reach the catchfree service." });
    });
}

// -- the push channel ---------------------------------------------------

/* Called for every Event the backend emits, off the /events stream below.
 * Keep it cheap and never let it throw: on the other side of it is the thread
 * draining openvpn's stdout. */
window.catchfreeEvent = function (evt) {
  if (!evt) { return; }
  ui.logs.push(evt);
  if (ui.logs.length > LOG_LIMIT) { ui.logs.shift(); }
  var began = false;
  if (evt.status === "fail") {
    ui.lastFail = evt;
  } else if (evt.status === "start" && evt.step === ui.steps[0]) {
    // A new attempt has begun; the old failure is history.
    ui.lastFail = null;
    ui.lastError = null;
    began = true;
  }
  /* Painted here, from ui.logs and nothing else. This is the whole point of
   * the local state: an event arriving mid-connect cannot wait for a
   * snapshot(), because the daemon is inside connect() and will not answer
   * one until it is over -- see the module comment. stepProgress() derives
   * the checklist from the event buffer, so everything the connecting card
   * shows is already in hand the moment this runs.
   *
   * A connect the GUI did not start (the CLI's, on the same daemon) also
   * arrives this way, which is why the first step's "start" sets the state
   * here rather than only in requestConnect. */
  if (began) { setLocalState("connecting"); } else { render(); }
  // The correction, behind the paint. The line above has already been kept
  // either way; this only ever overwrites it with something newer.
  refresh();
};

/* The event stream, read with fetch rather than the browser's own EventSource.
 *
 * EventSource is the obvious tool and cannot be used, for one reason: it has
 * no way to set a request header, and the token has to be in a header. The
 * alternative would be /events?t=<token>, which puts the capability back in
 * a URL -- on the first request and on every reconnect after it -- and that
 * is exactly what stripToken() above exists to prevent. So the stream is read
 * with fetch, which can carry the header, and the frames below are parsed the
 * same way EventSource would parse them: `data:` lines up to a blank line,
 * with `:` comment frames (the server's keep-alive) ignored.
 *
 * The reconnect loop is not decoration either. The server exits when its last
 * client goes away, and this stream IS the client -- so a stream that ended
 * on a hiccup and was never reopened would leave the window looking alive
 * while the process behind it shut down. Bounded, so a server that really is
 * gone stops being retried. */
var STREAM_RETRY_MS = 1000;
var STREAM_RETRIES = 30;

var streamFailures = 0;

function openEventStream() {
  if (typeof fetch !== "function") { return; }
  var headers = {};
  headers[TOKEN_HEADER] = token;
  fetch("/events", { headers: headers, credentials: "omit", cache: "no-store" })
    .then(function (response) {
      if (!response.ok || !response.body) {
        throw new Error("catchfree: /events refused (" + response.status + ")");
      }
      streamFailures = 0;      // a stream that opened is not a failing one
      return readEventStream(response.body.getReader());
    })
    .then(reopenEventStream, reopenEventStream);
}

function reopenEventStream() {
  streamFailures++;
  if (streamFailures > STREAM_RETRIES) { return; }
  setTimeout(openEventStream, STREAM_RETRY_MS);
}

/* Reads until the stream ends, delivering one frame at a time. Recursive
 * through .then(), never through the stack: each read is a new microtask. */
function readEventStream(reader) {
  var decoder = new TextDecoder();
  var buffer = "";
  function step() {
    return reader.read().then(function (chunk) {
      if (chunk.done) { return undefined; }
      buffer += decoder.decode(chunk.value, { stream: true });
      var cut = buffer.indexOf("\n\n");
      while (cut !== -1) {
        deliverFrame(buffer.slice(0, cut));
        buffer = buffer.slice(cut + 2);
        cut = buffer.indexOf("\n\n");
      }
      return step();
    });
  }
  return step();
}

function deliverFrame(frame) {
  var lines = frame.split("\n");
  var data = [];
  for (var i = 0; i < lines.length; i++) {
    if (lines[i].charAt(0) === ":") { continue; }          // keep-alive comment
    if (lines[i].indexOf("data:") !== 0) { continue; }
    data.push(lines[i].slice(5).replace(/^ /, ""));
  }
  if (!data.length) { return; }
  var evt = null;
  try {
    evt = JSON.parse(data.join("\n"));
  } catch (err) {
    return;                 // a frame we cannot read is not one to act on
  }
  window.catchfreeEvent(evt);
}

// -- wiring -------------------------------------------------------------

function wire() {
  el("login-form").addEventListener("submit", function (event) {
    event.preventDefault();
    var smsCode = event.target.elements.smsCode.value.trim();
    attemptLogin(smsCode, false);
  });

  el("send-sms").addEventListener("click", function () {
    attemptLogin(null, true);
  });

  el("search").addEventListener("input", function (event) {
    setFilter(event.target.value);
  });

  /* The fleet chips: combine with the search box (shownRows() applies both),
   * never replace it -- so a click here only ever swaps ui.fleetFilter and
   * re-renders, the same shape setFilter() already has. */
  var fleetFilterButtons = document.querySelectorAll(".fleet-filters button[data-filter]");
  Array.prototype.forEach.call(fleetFilterButtons, function (button) {
    button.addEventListener("click", function () {
      ui.fleetFilter = button.dataset.filter;
      if (ui.snapshot) { renderFleet(ui.snapshot); }
    });
  });

  var fleetSortButtons = document.querySelectorAll(".fleet-sort button[data-sort]");
  Array.prototype.forEach.call(fleetSortButtons, function (button) {
    button.addEventListener("click", function () {
      // #sort-last-seen starts (and can go back to) `hidden` the moment the
      // data stops supporting it -- hidden already keeps it out of the tab
      // order and off screen, but a click dispatched some other way (a test,
      // a stale reference) must not be able to select a sort that is not on
      // offer.
      if (button.hidden) { return; }
      ui.fleetSort = button.dataset.sort;
      if (ui.snapshot) { renderFleet(ui.snapshot); }
    });
  });

  /* One delegated listener for the card's controls, because renderCard
   * replaces them on every event it draws. data-action is the connect-state
   * vocabulary: "disconnect" (Cancel and Disconnect are the same call) and
   * "retry". data-note-action is the disconnect note's own, separate
   * vocabulary ("save"/"skip") -- checked second, and only when nothing
   * with a data-action was hit, so the two can never both fire for one
   * click. */
  el("card").addEventListener("click", function (event) {
    var action = event.target.closest("[data-action]");
    if (action && !action.disabled) {
      if (action.dataset.action === "disconnect") { requestDisconnect(); }
      if (action.dataset.action === "retry") { requestRetry(); }
      return;
    }
    var noteAction = event.target.closest("[data-note-action]");
    if (!noteAction || noteAction.disabled) { return; }
    if (noteAction.dataset.noteAction === "save") { saveNote(); }
    if (noteAction.dataset.noteAction === "skip") { skipNote(); }
  });

  /* The note form's own two fields. Handled directly here rather than
   * through a full render(): the textarea and select are rebuilt from
   * scratch on every render() (see noteForm(), and cardShell()'s own
   * comment on why the card's contents are always rebuilt, never patched),
   * and rebuilding them on every keystroke would drop the cursor position
   * and the field's own focus mid-sentence. So a keystroke only updates
   * ui.notePrompt's own state and the one control that depends on it
   * (Save's disabled attribute) -- the same shape setFilter()'s "input"
   * listener on the search box already has. */
  el("card").addEventListener("input", function (event) {
    if (!ui.notePrompt || event.target.name !== "note-message") { return; }
    ui.notePrompt.message = event.target.value;
    var save = el("card").querySelector('[data-note-action="save"]');
    if (save) { save.disabled = ui.notePrompt.pending || !ui.notePrompt.message.trim(); }
  });

  el("card").addEventListener("change", function (event) {
    if (!ui.notePrompt || event.target.name !== "note-category") { return; }
    ui.notePrompt.category = event.target.value;
  });

  el("fleet-rows").addEventListener("click", function (event) {
    var connectBtn = event.target.closest(".connect-btn");
    if (connectBtn) {
      requestConnect(connectBtn.dataset.id);
      return;
    }
    var button = event.target.closest(".row");
    if (!button) { return; }
    var id = button.dataset.id;
    // A click sets both cursors: it is also a reasonable place for the
    // keyboard cursor to continue from. Clicking the row that is already
    // expanded collapses it -- an accordion, not a one-way switch.
    ui.selected = id;
    var wasExpanded = String(ui.expanded) === String(id);
    ui.expanded = wasExpanded ? null : id;
    // Only on the transition INTO expanded -- never on a re-render that
    // merely keeps a row open, and never for a row that just collapsed. See
    // loadDeviceLog()'s own comment for why this is the one and only place
    // a device's logbook is fetched.
    if (!wasExpanded) { loadDeviceLog(id); }
    if (ui.snapshot) { renderFleet(ui.snapshot); }
  });

  /* / focuses search, Escape clears it (or, once it is already empty,
   * collapses whatever row is expanded), Up/Down move the keyboard cursor,
   * Enter connects the row it is on. Fleet-only: none of this means
   * anything on the login or blocked surface. */
  document.addEventListener("keydown", function (event) {
    if (document.body.dataset.surface !== "main") { return; }

    if (event.key === "/") {
      var target = event.target;
      var editing = target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA"
        || target.isContentEditable);
      if (editing) { return; }
      event.preventDefault();
      el("search").focus();
      return;
    }

    if (event.key === "Escape") {
      // Highest priority: an open note prompt is the most recent thing on
      // screen asking for attention, and Escape here must do exactly what
      // Skip does -- write nothing -- never fall through to the search box
      // or an expanded fleet row underneath it.
      if (ui.notePrompt) {
        event.preventDefault();
        skipNote();
        return;
      }
      var search = el("search");
      if (search.value) {
        event.preventDefault();
        search.value = "";
        setFilter("");
        return;
      }
      if (ui.expanded !== null) {
        event.preventDefault();
        ui.expanded = null;
        if (ui.snapshot) { renderFleet(ui.snapshot); }
      }
      return;
    }

    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      moveSelection(event.key === "ArrowDown" ? 1 : -1);
      return;
    }

    if (event.key === "Enter") {
      // A focused button (the row itself, or its own Connect button) already
      // answers Enter on its own -- the browser turns it into a click before
      // this bubbles here. Acting on it too would connect twice for one
      // keypress. This shortcut is for the rest of the time: focus in the
      // search box, or nowhere in particular.
      var focused = event.target;
      if (focused && (focused.tagName === "BUTTON" || focused.tagName === "A")) { return; }
      if (ui.selected === null) { return; }
      var row = findRow(ui.selected);
      if (!row || connectBlocked(row.status)) { return; }
      event.preventDefault();
      requestConnect(ui.selected);
    }
  });

  var filters = document.querySelectorAll(".log-filters button[data-source]");
  Array.prototype.forEach.call(filters, function (button) {
    button.addEventListener("click", function () {
      ui.logSource = button.dataset.source;
      Array.prototype.forEach.call(filters, function (other) {
        other.classList.toggle("on", other === button);
      });
      renderLogs();
    });
  });

  el("copy-log").addEventListener("click", function () {
    var text = logReport();
    if (navigator.clipboard) {
      navigator.clipboard.writeText(text).catch(function () { /* no clipboard here */ });
    }
  });

  el("blocked-retry").addEventListener("click", function () { refresh(); });

  /* An out-of-band "the world changed, re-read it" signal, for anything that
   * changes state without an Event to announce it. */
  window.addEventListener("catchfree:refresh", function () {
    refresh();
  });
}

/* Pre-fills the login form from a snapshot taken before this page ever
 * rendered anything -- catchfree web may have already tried (and, on
 * refusal, already know why) a login with ~/.catchfree.json or the
 * CATCHFREE_* env vars, entirely in Python, before the browser opened at
 * all (see bridge.py's Bridge.startup_login() and web/server.py's run()).
 * s.defaultAccount/s.defaultUser are the only two fields that trip -- there
 * is no defaultPassword, on purpose (CLAUDE.md's rule that a credential
 * never reaches the browser), so a refused auto-login always leaves the
 * password field for a person to fill in themselves.
 *
 * Called exactly once, from start(), off the very first snapshot -- never
 * from render(), which runs on every poll and event: a snapshot taken after
 * someone has started editing the form must not overwrite what they typed.
 * Only touches a field that is still blank, for the same reason. */
function applyLoginDefaults(s) {
  if (!s || s.loggedIn || !s.serviceOk) { return; }
  var form = el("login-form");
  if (s.defaultAccount && !form.elements.account.value) {
    form.elements.account.value = s.defaultAccount;
  }
  if (s.defaultUser && !form.elements.user.value) {
    form.elements.user.value = s.defaultUser;
  }
  // twoStep first: a login refused specifically for a missing 2FA code is
  // not a hard error, and must land on the same code-entry prompt a manual
  // attempt would -- never the generic error box (see showLoginError vs.
  // showTwoStep, and bridge.py's own "error is None in the twoStep case").
  if (s.twoStep) {
    showTwoStep(s.twoStep);
  } else if (s.loginError) {
    showLoginError(s.loginError);
  }
}

function start() {
  wire();
  // Before any call: every one of them carries this header, and a page that
  // never got a token can do nothing at all.
  token = acquireToken();
  // Started first and not waited on: the log replay below is a round trip,
  // and an event arriving during it must not be missed.
  openEventStream();
  return Promise.resolve(window.catchfree.logs(200)).then(function (got) {
    if (got && got.ok) { ui.logs = got.rows || []; }
    return refresh();
  }).then(function () {
    applyLoginDefaults(ui.snapshot);
  }).catch(function (err) {
    // A rejected promise here leaves an empty window and no console anyone
    // will see, so say something rather than nothing. The overwhelmingly
    // likely cause is a page opened without the token in its URL -- a
    // bookmark of the stripped address, or a hand-typed one -- for which
    // the fix is the URL `catchfree web` prints.
    console.error("catchfree: could not start (re-open the URL that "         // eslint-disable-line no-console
      + "`catchfree web` printed):", err);
  });
}

window.addEventListener("DOMContentLoaded", start);

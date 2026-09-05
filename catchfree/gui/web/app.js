/* catchfree -- the render skeleton.
 *
 * This file holds no protocol knowledge whatsoever. It calls window.catchfree
 * (Bridge, over pywebview's js_api -- or mock-bridge.js in a plain browser),
 * receives plain JSON, and puts it in the DOM. It never fetches, never parses
 * a fault code, never decides what a step means. If something here starts to
 * look like a rule about Talk2M, it belongs in Python.
 *
 * Everything is one function over one snapshot: render() reads ui.snapshot and
 * rewrites the surfaces from it, so there is exactly one path from state to
 * pixels and no incremental DOM patching to get out of step with the truth.
 *
 * The connection card, the fleet table, the stats panel, the log pane and the
 * settings sheet are each their own task. What is here is the skeleton they
 * replace: enough to prove the shell, the surface switching and the design
 * tokens work against a real 280-row fleet.
 */

"use strict";

var ui = {
  snapshot: null,   // the last snapshot(), verbatim
  steps: [],        // the connect steps, from the bridge -- never a literal here
  filter: "",       // the search box, lowercased
  logs: [],         // events, oldest first, capped
  logSource: "all",
  selected: null,   // the highlighted fleet row (no protocol effect yet)
  lastFail: null,   // the last "fail" event, until the next attempt starts
  fleetKey: null    // what the rows were last built from; see renderFleet
};

var LOG_LIMIT = 500;      // matches backend.LOG_LIMIT
// Escaped rather than written literally: these files are loaded from file://,
// where a script's encoding is inherited rather than declared, and a mojibake
// dash in every empty field is a bad way to find that out.
var DASH = "\u2014";        // em dash: what a null reads as
var MIDDOT = " \u00b7 ";    // separator inside one field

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
 * "null" or an empty gap would both be lies; a dash is neither. */
function value(v) {
  return (v === null || v === undefined || v === "") ? DASH : String(v);
}

function fact(label, v) {
  var wrap = document.createElement("div");
  wrap.appendChild(node("dt", null, label));
  wrap.appendChild(node("dd", null, value(v)));
  return wrap;
}

// -- the bridge ---------------------------------------------------------

/* window.catchfree is injected by the host: mock-bridge.js in a browser, the
 * Bridge object over pywebview's js_api in the app. pywebview publishes its
 * api object asynchronously and announces it with "pywebviewready", so a page
 * that renders at DOMContentLoaded can be earlier than the bridge it needs. */
function adopt() {
  if (!window.catchfree && window.pywebview && window.pywebview.api) {
    window.catchfree = window.pywebview.api;
  }
  return Boolean(window.catchfree);
}

function bridgeReady() {
  // Checked before the listener goes on, not only inside it: pywebviewready
  // can have fired already, and a listener added afterwards never hears it --
  // which would leave an empty window waiting for an event that is past.
  if (adopt()) { return Promise.resolve(); }
  return new Promise(function (resolve) {
    window.addEventListener("pywebviewready", function () {
      adopt();
      resolve();
    }, { once: true });
  });
}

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

function refresh() {
  return Promise.resolve(window.catchfree.snapshot()).then(function (snapshot) {
    ui.snapshot = snapshot;
    if (!ui.steps.length) {
      return loadSteps(snapshot).then(function (steps) {
        ui.steps = steps;
        render();
      });
    }
    render();
  });
}

// -- render -------------------------------------------------------------

function render() {
  var s = ui.snapshot;
  if (!s) { return; }
  document.body.dataset.state = s.state;
  /* serviceOk false means the privileged helper is not answering: no fleet,
   * no tunnel, and nothing the login form could usefully do either. */
  document.body.dataset.surface = !s.serviceOk ? "blocked" : (s.account ? "main" : "login");
  el("who-account").textContent = value(s.account);
  el("who-user").textContent = value(s.user);
  renderCard(s);
  renderFleet(s);
  renderLogs();
}

/* The skeleton of the connection card. Task 8 owns the real one -- the staged
 * checklist, the disconnect control, the elapsed time. What matters here is
 * that data-card is the single word the whole chrome colours itself from, and
 * that it is also mirrored onto <body> so the topbar rail can read it. */
function renderCard(s) {
  var card = el("card");
  var status = s.status || {};
  var device = status.device || null;
  var failed = s.state === "idle" && ui.lastFail;
  var kind = failed ? "failed" : s.state;

  card.dataset.card = kind;
  document.body.dataset.card = kind;
  card.textContent = "";
  card.appendChild(node("p", "eyebrow", "Connection"));

  var headline = "Not connected";
  var note = "Choose a device to open a tunnel.";
  var noteKind = "";
  if (kind === "connecting") {
    headline = device ? "Connecting " + device.name : "Connecting";
    note = lastStepMessage();
    noteKind = "warn";
  } else if (kind === "connected") {
    headline = device ? "Connected to " + device.name : "Connected";
    note = status.conflict
      ? status.conflict + " overlaps a network you are already on; routed by host instead."
      : "";
    noteKind = status.conflict ? "warn" : "";
  } else if (kind === "disconnecting") {
    headline = "Disconnecting";
    note = "";
    noteKind = "warn";
  } else if (kind === "failed") {
    headline = "Connection failed";
    note = ui.lastFail.message || "";
    noteKind = "bad";
  }

  card.appendChild(node("p", "card-headline", headline));
  if (note) {
    var noteEl = node("p", "card-note", note);
    if (noteKind) { noteEl.dataset.note = noteKind; }
    card.appendChild(noteEl);
  }

  if (kind === "connected" || kind === "connecting") {
    var facts = node("dl", "facts");
    facts.appendChild(fact("Interface", status.ifname));
    facts.appendChild(fact("VPN address", status.vpnIp));
    facts.appendChild(fact("Gateway", status.gateway));
    facts.appendChild(fact("Routes", (status.routes || []).join("  ") || null));
    card.appendChild(facts);
  }
}

/* What the connect sequence last said about itself. Step "log" is skipped:
 * that is openvpn's own stdout, which belongs in the log pane -- the card
 * should be showing which stage we are at, not the newest line of noise. */
function lastStepMessage() {
  for (var i = ui.logs.length - 1; i >= 0; i--) {
    if (ui.logs[i].step !== "log") { return ui.logs[i].message; }
  }
  return "";
}

function matches(row, filter) {
  if (!filter) { return true; }
  var hay = [row.name, row.description, row.sn, row.lanIp, row.vpnIp, row.status];
  for (var i = 0; i < hay.length; i++) {
    if (hay[i] && String(hay[i]).toLowerCase().indexOf(filter) !== -1) { return true; }
  }
  return false;
}

/* The skeleton of the fleet list. Task 7 owns the real table; this exists so
 * the shell is judged against 280 real-looking rows rather than an empty box.
 *
 * Rebuilding 280 rows on every event would be wasteful during a connect (the
 * openvpn pump emits a line at a time), so the list is rebuilt only when
 * something it actually depends on changed. The key has to include the state
 * as well as the device: a row's vpnIp is filled in only once the tunnel is
 * actually up, and the device id is already set while it is still coming up,
 * so the id alone would leave the connected row unmarked. */
function renderFleet(s) {
  var rows = s.fleet || [];
  var filter = ui.filter;
  var shown = filter ? rows.filter(function (row) { return matches(row, filter); }) : rows;
  var connected = (s.status && s.status.device) ? s.status.device.id : "";

  el("fleet-count").textContent = filter
    ? shown.length + " / " + rows.length
    : rows.length + " devices, " + rows.filter(function (row) {
        return row.status === "online";
      }).length + " online";
  el("fleet-empty").hidden = shown.length !== 0;

  var key = [rows.length, s.deviceCount, filter, ui.selected, s.state, connected,
             rows.length ? rows[0].id : "", rows.length ? rows[rows.length - 1].id : ""].join("|");
  if (key === ui.fleetKey) { return; }
  ui.fleetKey = key;

  var list = el("fleet-rows");
  var frag = document.createDocumentFragment();
  for (var i = 0; i < shown.length; i++) {
    frag.appendChild(fleetRow(shown[i]));
  }
  list.textContent = "";
  list.appendChild(frag);
}

function fleetRow(row) {
  var item = document.createElement("li");
  var button = node("button", "row");
  button.type = "button";
  button.dataset.id = row.id;
  button.dataset.status = row.status;
  button.title = row.sn ? row.name + "  " + row.sn : row.name;
  if (String(ui.selected) === String(row.id)) { button.setAttribute("aria-current", "true"); }
  // vpnIp is filled in for the connected device and nothing else, so it is
  // also the answer to "which of these 280 do I have a tunnel to".
  if (row.vpnIp) { button.dataset.connected = "true"; }

  var note = row.description || "";
  if (row.status !== "online" && row.status !== "offline") {
    note = note ? row.status + MIDDOT + note : row.status;
  }

  button.appendChild(node("span", "dot"));
  button.appendChild(node("span", "row-name", row.name));
  button.appendChild(node("span", "row-note", note));
  button.appendChild(node("span", "row-ip mono", value(row.vpnIp || row.lanIp)));
  item.appendChild(button);
  return item;
}

/* An Event is (step, status, message, detail) and carries no source field, so
 * the filter buttons derive one: the openvpn pump is the only thing that emits
 * step "log", the connect sequence emits the steps the bridge listed, and
 * anything else came from the API layer. */
function sourceOf(step) {
  if (step === "log") { return "openvpn"; }
  return ui.steps.indexOf(step) !== -1 ? "session" : "api";
}

function renderLogs() {
  var body = el("log-body");
  // Follow the tail only if the reader is already at it. Yanking someone back
  // down mid-connect, while they are reading the line that just scrolled past,
  // is the one thing a log pane must not do.
  var atTail = body.scrollHeight - body.scrollTop - body.clientHeight < 24;
  var frag = document.createDocumentFragment();
  for (var i = 0; i < ui.logs.length; i++) {
    var evt = ui.logs[i];
    if (ui.logSource !== "all" && sourceOf(evt.step) !== ui.logSource) { continue; }
    var line = node("span", "log-line", logLine(evt));
    line.dataset.status = evt.status;
    line.dataset.source = sourceOf(evt.step);
    frag.appendChild(line);
  }
  body.textContent = "";
  body.appendChild(frag);
  if (atTail) { body.scrollTop = body.scrollHeight; }
}

function logLine(evt) {
  var head = evt.step === "log" ? "" : evt.step + "  ";
  var tail = evt.detail ? "  (" + evt.detail + ")" : "";
  return head + evt.message + tail;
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
// "\u2026" rather than a literal ellipsis: escaped like DASH/MIDDOT above --
// these files load from file://, where a script inherits its encoding
// rather than declaring one.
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
 * or null/undefined to clear the box. Built with createElement/textContent
 * only: this renders text a Talk2M fault chose, which must never be trusted
 * with innerHTML. The sentence is the primary text; the fault code (if any)
 * trails it in small monospace, for searching, never as the headline; the
 * hint (if any) sits on its own line beneath. */
function showLoginError(error) {
  var box = el("login-error");
  box.textContent = "";
  if (!error) {
    box.hidden = true;
    return;
  }
  box.appendChild(node("span", null, error.message || "Login failed."));
  if (error.code) {
    box.appendChild(document.createTextNode(" "));
    box.appendChild(node("span", "mono error-code", error.code));
  }
  if (error.hint) {
    box.appendChild(node("span", "error-hint", error.hint));
  }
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
        return refresh();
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
      // one of its three shapes, is not a documented path -- bridge.py's own
      // module docstring says a Bridge method must never raise across the
      // webview boundary. Handled anyway, defensively: a rejected promise
      // here must still leave the form usable, not stuck disabled forever.
      setLoginBusy(false);
      showLoginError({ message: "Could not reach the catchfree service." });
    });
}

// -- the push channel ---------------------------------------------------

/* Python calls this through evaluate_js for every Event the backend emits.
 * Keep it cheap and never let it throw: on the other side of it is the thread
 * draining openvpn's stdout. */
window.catchfreeEvent = function (evt) {
  if (!evt) { return; }
  ui.logs.push(evt);
  if (ui.logs.length > LOG_LIMIT) { ui.logs.shift(); }
  if (evt.status === "fail") {
    ui.lastFail = evt;
  } else if (evt.status === "start" && evt.step === ui.steps[0]) {
    ui.lastFail = null;   // a new attempt has begun; the old failure is history
  }
  // An event can land before the bridge is in hand (the mock's own hooks can
  // push one at any time). Keep the line either way; just do not go asking a
  // bridge that is not there yet for a snapshot.
  if (window.catchfree) { refresh(); }
};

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
    ui.filter = event.target.value.trim().toLowerCase();
    if (ui.snapshot) { renderFleet(ui.snapshot); }
  });

  el("fleet-rows").addEventListener("click", function (event) {
    var button = event.target.closest(".row");
    if (!button) { return; }
    // Selection only. Opening a tunnel acts on real hardware at a customer
    // site, so it stays unwired until the task that owns the fleet table.
    ui.selected = button.dataset.id;
    if (ui.snapshot) { renderFleet(ui.snapshot); }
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
    var text = el("log-body").textContent;
    if (navigator.clipboard) {
      navigator.clipboard.writeText(text).catch(function () { /* no clipboard here */ });
    }
  });

  el("open-settings").addEventListener("click", function () {
    el("settings").showModal();
  });

  el("blocked-retry").addEventListener("click", function () { refresh(); });

  /* An out-of-band "the world changed, re-read it" signal, for anything that
   * changes state without an Event to announce it. The browser mock uses it to
   * pose the UI for screenshots. */
  window.addEventListener("catchfree:refresh", function () {
    if (window.catchfree) { refresh(); }
  });
}

function start() {
  wire();
  return bridgeReady().then(function () {
    return Promise.resolve(window.catchfree.logs(200));
  }).then(function (got) {
    if (got && got.ok) { ui.logs = got.rows || []; }
    return refresh();
  }).catch(function (err) {
    // A rejected promise here leaves an empty window and no console anyone
    // will see, so say something rather than nothing.
    console.error("catchfree: could not start:", err);   // eslint-disable-line no-console
  });
}

window.addEventListener("DOMContentLoaded", start);

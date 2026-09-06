/* catchfree -- the render skeleton.
 *
 * This file holds no protocol knowledge whatsoever. It calls window.catchfree
 * (Bridge, over pywebview's js_api -- or, for a browser URL that explicitly
 * asks for it with ?mock=1, the fixture in mock-bridge.js), receives plain
 * JSON, and puts it in the DOM. It never fetches, never parses a fault code,
 * never decides what a step means. If something here starts to look like a
 * rule about Talk2M, it belongs in Python.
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
// Escaped rather than written literally: these files are loaded from file://,
// where a script's encoding is inherited rather than declared, and a mojibake
// dash in every empty field is a bad way to find that out.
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
    wrap.appendChild(node("dd", null, value(values[i])));
  }
  return wrap;
}

/* The one way a refusal is written down, shared by the login panel and the
 * connection card. error is {code, message, hint}, any of which can be missing.
 * The sentence is the primary text; the fault code (if any) trails it in small
 * monospace, for searching, never as the headline; the hint (if any) sits on
 * its own line beneath.
 *
 * Built with createElement/textContent only. This is text a Talk2M fault
 * chose, in a webview with a Python bridge attached, and innerHTML here would
 * be an escalation path, not a formatting shortcut. */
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

/* window.catchfree is injected by the host: the Bridge object over pywebview's
 * js_api in the app, or -- in a plain browser, and only when the URL asks for
 * it -- mock-bridge.js. pywebview publishes its api object asynchronously and
 * announces it with "pywebviewready", so a page that renders at
 * DOMContentLoaded can be earlier than the bridge it needs.
 *
 * The real bridge OUTRANKS whatever is already installed, rather than only
 * filling in for an absent one. Under pywebview window.catchfree is never
 * anything else, so this changes nothing there; what it buys is that no
 * fixture, however it got loaded, can outlive the daemon's arrival. That is
 * the third layer of the same rule -- index.html does not load the fixture,
 * the fixture refuses to install without ?mock=1, and if both of those were
 * somehow defeated the bridge still wins here. */
function adopt() {
  if (window.pywebview && window.pywebview.api) {
    window.catchfree = window.pywebview.api;
  }
  return Boolean(window.catchfree);
}

/* Whether this page was asked, explicitly, to run on the browser fixture.
 *
 * ?mock=1 in the URL, and nothing else. A pywebview window cannot carry it:
 * gui/app.py hands webview a file:// path to index.html with no query string,
 * and there is no navigation on this page that could add one -- so under the
 * app this returns false at every moment of the page's life, and
 * mock-bridge.js is never even fetched.
 *
 * Deliberately NOT a "is the real bridge here yet?" test. That question has
 * no stable answer at load time -- pywebview publishes window.pywebview
 * asynchronously -- so every version of it can be asked before the answer
 * exists and lose. The fixture used to ask exactly that, from an
 * unconditional <script> tag in index.html, and won: it installed its 280
 * invented Belgian sites over the live bridge and the window showed them as a
 * real fleet. A race needs two runners; the point of this shape is that the
 * fixture never starts. */
function fixtureRequested() {
  var search = (window.location && window.location.search) || "";
  return /(^|[?&])mock=1(&|$)/.test(search);
}

/* Fetches the fixture the way a <script src> in the markup would have, and
 * resolves once it has run. Only ever called behind fixtureRequested(). */
function loadFixture() {
  return new Promise(function (resolve, reject) {
    var script = document.createElement("script");
    script.src = "mock-bridge.js";
    script.addEventListener("load", function () { resolve(); });
    script.addEventListener("error", function () {
      reject(new Error("mock-bridge.js could not be loaded"));
    });
    document.head.appendChild(script);
  });
}

var bridgeWaiting = [];    // start()'s resolver, while there is no bridge yet

function onPywebviewReady() {
  adopt();
  var waiting = bridgeWaiting.splice(0, bridgeWaiting.length);
  waiting.forEach(function (resolve) { resolve(); });
  /* Nobody was waiting, so the window was already running -- on a fixture,
   * since that is the only other thing that can set window.catchfree. adopt()
   * has just replaced it; re-read everything from the bridge that actually
   * opens tunnels, so no invented row survives the handover. */
  if (!waiting.length && ui.snapshot) { refresh().catch(function () {}); }
}

function bridgeReady() {
  /* The listener goes on FIRST and stays on even when a bridge is already in
   * hand. Two separate reasons, both learned the hard way:
   *   - adopt() below has to run after it is registered, not before, because
   *     pywebviewready may already have fired and a listener added afterwards
   *     never hears it -- that would leave an empty window waiting on an
   *     event that is in the past;
   *   - and registering it unconditionally is what makes "the real bridge
   *     always wins" true at every moment rather than only at this one. If a
   *     fixture is installed (a browser URL that asked for one), the daemon
   *     turning up later still takes the name.
   * It is a once-listener: in a plain browser it never fires and costs
   * nothing, and under pywebview it runs exactly once. */
  window.addEventListener("pywebviewready", onPywebviewReady, { once: true });
  if (adopt()) { return Promise.resolve(); }
  return new Promise(function (resolve) { bridgeWaiting.push(resolve); });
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
 * blocking round trip on ServiceBackend's one socket and a fresh thread on
 * pywebview's side, so an unguarded connect parks a couple of hundred of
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
   * no tunnel, and nothing the login form could usefully do either. */
  document.body.dataset.surface = !s.serviceOk ? "blocked" : (s.account ? "main" : "login");
  el("who-account").textContent = value(s.account);
  el("who-user").textContent = value(s.user);
  renderDataMark(s);
  renderCard(s);
  renderFleet(s);
  renderLogs();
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
// Escaped middle dot, like DASH/MIDDOT above: these files load from file://.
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

// 1. idle -- and this is the one that has to be a single line.
function renderIdleCard(shell, s) {
  cardLine(shell, "Not connected", metaText(identity(s)));
}

/* account · user · N devices: the answer to "am I looking at the right
 * account", which is the only thing worth carrying on a collapsed line. An
 * unknown count is a dash -- 0 devices is a real answer, and this is not it. */
function identity(s) {
  var count = s.deviceCount;
  var known = count !== null && count !== undefined;
  return [value(s.account), value(s.user),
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
  facts.appendChild(fact("Gateway", status.gateway));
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
 * the full shape and lean on value()/formatRate()/formatBytes() for nulls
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
    // raising across the webview boundary), but a rejection that left the
    // flag latched would stop the panel for good.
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

/* Name, description, serial, LAN IP -- exactly the four fields a person
 * scanning 280 customer sites would type a fragment of. vpnIp and status
 * are deliberately excluded: vpnIp is empty for 279 of 280 rows, and status
 * already has its own dot plus the accessible label built in rowLabel(). */
function matches(row, filter) {
  if (!filter) { return true; }
  var hay = [row.name, row.description, row.sn, row.lanIp];
  for (var i = 0; i < hay.length; i++) {
    if (hay[i] && String(hay[i]).toLowerCase().indexOf(filter) !== -1) { return true; }
  }
  return false;
}

/* The filtered view every render, keyboard move and the perf harness all
 * share -- one definition of "what's on screen right now", so a selection
 * index computed here can never disagree with what renderFleet() drew. */
function shownRows(s) {
  var rows = (s && s.fleet) || [];
  return ui.filter ? rows.filter(function (row) { return matches(row, ui.filter); }) : rows;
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
function rowLabel(row) {
  var parts = [row.name, statusWord(row.status)];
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
// vpn.py's planning and mock-bridge.js's own routeFields()).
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
  if (network === null || prefix === null) { return value(row.lanIp); }
  return network + "/" + prefix;
}

/* The fleet list: searchable, one row expandable at a time, a keyboard
 * cursor independent of which row is expanded. Rebuilding on every event
 * would be wasteful during a connect (the openvpn pump emits a line at a
 * time), so the list is rebuilt only when something it actually depends on
 * changed -- the key covers the row set, the filter, both cursors, and the
 * connected device (a row's vpnIp fills in once the tunnel is up, and the
 * device id is already set while it is still coming up, so the id alone
 * would leave the connected row unmarked). Rows are built in one pass into a
 * DocumentFragment and swapped in with a single textContent clear plus one
 * append -- never 280 individual appendChild calls into a live list, which
 * would force a layout read between every one of them. */
function renderFleet(s) {
  var rows = s.fleet || [];
  var filter = ui.filter;
  var shown = shownRows(s);
  var connected = (s.status && s.status.device) ? s.status.device.id : "";

  el("fleet-count").textContent = filter ? shown.length + " / " + rows.length : String(rows.length);
  el("fleet-empty").hidden = shown.length !== 0;

  // A selection or an expanded row that just filtered off-screen points at
  // nothing on screen to scroll to or connect -- drop it rather than leave
  // it a ghost until it happens to reappear.
  if (ui.selected !== null && !shown.some(function (row) { return String(row.id) === String(ui.selected); })) {
    ui.selected = null;
  }
  if (ui.expanded !== null && !rows.some(function (row) { return String(row.id) === String(ui.expanded); })) {
    ui.expanded = null;
  }

  var key = [rows.length, s.deviceCount, filter, ui.selected, ui.expanded, s.state, connected,
             rows.length ? rows[0].id : "", rows.length ? rows[rows.length - 1].id : ""].join("|");
  if (key === ui.fleetKey) { return; }
  ui.fleetKey = key;

  var list = el("fleet-rows");
  var frag = document.createDocumentFragment();
  var selectedNode = null;
  for (var i = 0; i < shown.length; i++) {
    var item = fleetRow(shown[i]);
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

function fleetRow(row) {
  var item = document.createElement("li");
  var expanded = String(ui.expanded) === String(row.id);
  var selected = String(ui.selected) === String(row.id);
  var label = rowLabel(row);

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
  // vpnIp is filled in for the connected device and nothing else, so it is
  // also the answer to "which of these 280 do I have a tunnel to".
  if (row.vpnIp) { button.dataset.connected = "true"; }

  button.appendChild(node("span", "dot"));
  button.appendChild(node("span", "row-name", row.name));
  button.appendChild(node("span", "row-note", row.description || ""));
  button.appendChild(node("span", "row-ip mono", subnetOf(row)));
  item.appendChild(button);

  if (expanded) { item.appendChild(fleetDetail(row)); }
  return item;
}

function fleetDetail(row) {
  var wrap = document.createElement("div");
  wrap.className = "row-detail";
  wrap.id = "fleet-detail-" + row.id;
  wrap.setAttribute("role", "group");
  wrap.setAttribute("aria-label", row.name + " details");

  var facts = node("dl", "facts");
  facts.appendChild(fact("Description", row.description));
  facts.appendChild(fact("Serial", row.sn));
  facts.appendChild(fact("LAN IP", row.lanIp));
  facts.appendChild(fact("Subnet mask", row.subnetMask));
  facts.appendChild(fact("VPN address", row.vpnIp));
  wrap.appendChild(facts);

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
    }
    return refresh();
  });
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
    "backend " + value(s.backendKind) + MIDDOT + "state " + value(s.state)
  ];
  for (var i = 0; i < ui.logs.length; i++) {
    var evt = ui.logs[i];
    if (ui.logSource !== "all" && sourceOf(evt.step) !== ui.logSource) { continue; }
    lines.push(logLine(evt));
  }
  return lines.join("\n");
}

// -- settings -------------------------------------------------------------

/* bridge.SETTINGS_DEFAULTS' own key names, and only its key names: this list
 * is what readSettingsForm() sends to set_settings() and what
 * fillSettingsForm() expects back from get_settings(). It exists so the two
 * functions below share one definition of "the settings fields" rather than
 * each hand-listing form.elements names that could drift apart from one
 * another -- it is NOT a copy of bridge.py's schema (this file holds no
 * protocol or persistence logic, only these five field names, which are
 * exactly the <input>/<select> names already written into index.html's
 * #settings-form). set_settings() itself is still the one place a key is
 * actually accepted or rejected; sending an unknown name here would just be
 * silently dropped there. */
var SETTINGS_FIELDS = ["openvpnPath", "protocol", "apiHost", "clientRevision", "logVerbosity"];

function fillSettingsForm(settings) {
  var form = el("settings-form");
  for (var i = 0; i < SETTINGS_FIELDS.length; i++) {
    var name = SETTINGS_FIELDS[i];
    var field = form.elements[name];
    if (field) { field.value = (settings && settings[name]) || ""; }
  }
}

function readSettingsForm() {
  var form = el("settings-form");
  var out = {};
  for (var i = 0; i < SETTINGS_FIELDS.length; i++) {
    var name = SETTINGS_FIELDS[i];
    var field = form.elements[name];
    out[name] = field ? field.value : "";
  }
  return out;
}

/* Opened fresh every time, never from a cache: returnValue is reset to ""
 * before showModal() (see wire()'s own "close" listener for why -- Escape
 * does not set it, so a stale "save" from an earlier visit must not survive
 * to this one), and the fields are re-filled from get_settings() on every
 * open rather than kept from the last time the dialog was open, so two opens
 * never show stale data if something else changed the file on disk between
 * them. If the bridge has no get_settings (a bare mock, or a future bridge
 * that has not grown one yet), the dialog still opens -- with whatever
 * index.html's own <option selected>/blank defaults already show, which is
 * the one place this file is allowed to know what "no settings yet" looks
 * like, since that is markup, not schema knowledge duplicated from Python. */
function openSettings() {
  var dialog = el("settings");
  dialog.returnValue = "";
  if (window.catchfree && typeof window.catchfree.get_settings === "function") {
    Promise.resolve(window.catchfree.get_settings()).then(function (result) {
      if (result && result.ok) { fillSettingsForm(result.settings); }
    });
  }
  dialog.showModal();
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
  // The correction, behind the paint, and only if there is a bridge to ask:
  // an event can land before one is in hand (the mock's own hooks can push at
  // any time). The line above has already been kept either way.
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
    setFilter(event.target.value);
  });

  /* One delegated listener for the card's controls, because renderCard
   * replaces them on every event it draws. data-action is the whole
   * vocabulary: "disconnect" (Cancel and Disconnect are the same call) and
   * "retry". */
  el("card").addEventListener("click", function (event) {
    var button = event.target.closest("[data-action]");
    if (!button || button.disabled) { return; }
    if (button.dataset.action === "disconnect") { requestDisconnect(); }
    if (button.dataset.action === "retry") { requestRetry(); }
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
    ui.expanded = (String(ui.expanded) === String(id)) ? null : id;
    if (ui.snapshot) { renderFleet(ui.snapshot); }
  });

  /* / focuses search, Escape clears it (or, once it is already empty,
   * collapses whatever row is expanded), Up/Down move the keyboard cursor,
   * Enter connects the row it is on. Fleet-only: none of this means
   * anything on the login or blocked surface, and the settings sheet has
   * its own focus while open. */
  document.addEventListener("keydown", function (event) {
    if (document.body.dataset.surface !== "main") { return; }
    var settings = el("settings");
    if (settings && settings.open) { return; }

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

  el("open-settings").addEventListener("click", openSettings);

  /* Save (type="submit", value="save") is deliberately the ONLY submitter
   * left in #settings-form. It used to share that role with the X button,
   * and a browser submits a form on Enter-in-a-text-field via the first
   * submit button in DOM order -- which was the X, sitting first in the
   * header -- so typing an API host override and hitting Enter silently
   * discarded it instead of saving. The X now closes imperatively (see the
   * click listener right below) instead of being a second submitter, which
   * both fixes that and means Enter anywhere in the form does what a person
   * typing into a settings dialog expects: save. */
  el("settings-close").addEventListener("click", function () {
    el("settings").close("close");
  });

  /* method="dialog" means Save's submit closes the dialog and sets
   * returnValue to its own value ("save"), with no listener of ours needed
   * for the closing itself. This is the one place that matters: only a
   * "save" close actually writes anything, via set_settings(); the X
   * button's close("close") above, or Escape (the platform's own default
   * action on a modal <dialog>, untouched here), discard whatever is in the
   * form. openSettings() resets returnValue to "" on every open specifically
   * so Escape -- which does not set returnValue itself -- cannot read as a
   * leftover "save" from an earlier visit. */
  el("settings").addEventListener("close", function () {
    var dialog = el("settings");
    if (dialog.returnValue !== "save") { return; }
    if (!window.catchfree || typeof window.catchfree.set_settings !== "function") { return; }
    window.catchfree.set_settings(readSettingsForm());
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
  // The fixture, if and only if the URL asked for one, BEFORE bridgeReady():
  // in a plain browser it is the only thing that will ever set
  // window.catchfree, so waiting for the bridge first would wait forever.
  var fixture = fixtureRequested() ? loadFixture() : Promise.resolve();
  return fixture.then(function () {
    return bridgeReady();
  }).then(function () {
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

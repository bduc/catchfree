"use strict";

/* Loads catchfree/web/assets/app.js into a fake page and hands the test a handle
 * on it.
 *
 * The script is a plain <script> file, not a module -- deliberately: it is
 * served as-is by catchfree/web/server.py, with no build step. So it is run in
 * a node:vm context whose global IS the window object, exactly as a browser
 * would. That has one useful consequence for testing: every top-level `var`
 * and `function` in app.js becomes a property of that context, so a test can
 * call render(), read ui, or drive requestConnect() directly, with no exports
 * added to the shipped file for the tests' benefit.
 *
 * WHAT STANDS IN FOR WHAT, because this is the whole reason the GUI moved off
 * pywebview. There is no stand-in for bridge.py anywhere in this directory
 * any more: the fixture that used to be one (mock-bridge.js) is deleted, and
 * server.test.js runs this same app.js against the REAL Python server over a
 * real socket. What the transport below stands in for is the SERVER, and only
 * so that a test can do the two things a real server will not: hold a request
 * open indefinitely (which is exactly what the daemon does for the 5-20
 * seconds of a connect) and answer with a scripted snapshot. It speaks the
 * server's wire contract -- POST /api/<method> with the token in a header,
 * `data:` frames on /events -- and refuses anything the real one refuses, so
 * a front end that only works against this one is a bug this file can see.
 */

var fs = require("fs");
var path = require("path");
var vm = require("vm");

var dom = require("./dom.js");

var WEB_DIR = path.join(__dirname, "..", "..", "catchfree", "web", "assets");

// Must match catchfree/web/server.py's TOKEN_HEADER.
var TOKEN_HEADER = "X-Catchfree-Token";
var TOKEN = "test-token";

function readWeb(name) {
  return fs.readFileSync(path.join(WEB_DIR, name), "utf8");
}

/* The methods /api will dispatch, and how each one's JSON body maps onto the
 * bridge object below. Mirrors GuiServer._build_api: a name that is not here
 * is a 404, exactly as it is there, so app.js cannot come to depend on a
 * method the server would refuse. */
var API = {
  snapshot: function (bridge) { return bridge.snapshot(); },
  steps: function (bridge) { return bridge.steps(); },
  status: function (bridge) { return bridge.status(); },
  stats: function (bridge) { return bridge.stats(); },
  fleet: function (bridge) { return bridge.fleet(); },
  logs: function (bridge, body) { return bridge.logs(body.limit); },
  connect: function (bridge, body) { return bridge.connect(body.device_id); },
  disconnect: function (bridge) { return bridge.disconnect(); },
  login: function (bridge, body) {
    return bridge.login(body.account, body.user, body.password,
                        body.sms_code, body.send_sms);
  },
  get_settings: function (bridge) { return bridge.get_settings(); },
  set_settings: function (bridge, body) { return bridge.set_settings(body.patch); },
  device_log: function (bridge, body) { return bridge.device_log(body.device_id, body.limit); },
  add_device_log: function (bridge, body) {
    return bridge.add_device_log(body.device_id, body.message, body.categories);
  },
  log_categories: function (bridge) { return bridge.log_categories(); }
};

/* A readable stream shaped like the one fetch() hands back for /events:
 * getReader().read() resolves with {done, value}, value being bytes. */
function makeByteStream() {
  var waiting = [];      // readers with nothing to read yet
  var queued = [];       // chunks with nobody reading yet
  var done = false;
  var stream = {
    push: function (text) {
      var chunk = { done: false, value: Buffer.from(text, "utf8") };
      if (waiting.length) { waiting.shift()(chunk); return; }
      queued.push(chunk);
    },
    close: function () {
      done = true;
      while (waiting.length) { waiting.shift()({ done: true, value: undefined }); }
    },
    closed: function () { return done; },
    reader: {
      read: function () {
        if (queued.length) { return Promise.resolve(queued.shift()); }
        if (done) { return Promise.resolve({ done: true, value: undefined }); }
        return new Promise(function (resolve) { waiting.push(resolve); });
      }
    }
  };
  return stream;
}

function jsonResponse(status, value) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    body: null,
    json: function () { return Promise.resolve(value); }
  };
}

/* fetch(), as catchfree/web/server.py answers it.
 *
 * Every request is recorded, so a test can assert on what was actually sent
 * -- above all that the token went in a header and the password went in the
 * body. */
function makeTransport(bridge, options) {
  var transport = {
    token: options.token,
    requests: [],
    streams: [],
    streamOpens: 0,
    eventsStatus: 200,      // set to 403 to refuse the stream
    apiStatus: null         // set to a number to refuse every /api call
  };

  transport.lastStream = function () {
    return transport.streams[transport.streams.length - 1] || null;
  };

  /* One SSE frame, as the server writes it. The tests' `app.emit` goes
   * through here, so every event in this suite is parsed by app.js's own
   * stream reader rather than handed to it as an object. */
  transport.emit = function (event) {
    var stream = transport.lastStream();
    if (!stream || stream.closed()) { return false; }
    stream.push("data: " + JSON.stringify(event) + "\n\n");
    return true;
  };

  transport.ping = function () {
    var stream = transport.lastStream();
    if (stream) { stream.push(": ping\n\n"); }
  };

  transport.dropStream = function () {
    var stream = transport.lastStream();
    if (stream) { stream.close(); }
  };

  transport.fetch = function (url, init) {
    init = init || {};
    var headers = init.headers || {};
    var record = { url: url, method: init.method || "GET", headers: headers,
                   body: init.body, credentials: init.credentials };
    transport.requests.push(record);

    if (headers[TOKEN_HEADER] !== transport.token) {
      // Exactly what the server does: no token, no answer, whatever else the
      // request carried.
      return Promise.resolve(jsonResponse(403, null));
    }

    if (url === "/events") {
      transport.streamOpens++;
      if (transport.eventsStatus !== 200) {
        return Promise.resolve(jsonResponse(transport.eventsStatus, null));
      }
      var stream = makeByteStream();
      transport.streams.push(stream);
      stream.push(": open\n\n");
      return Promise.resolve({
        ok: true, status: 200,
        body: { getReader: function () { return stream.reader; } },
        json: function () { return Promise.reject(new Error("not json")); }
      });
    }

    if (url.indexOf("/api/") !== 0) { return Promise.resolve(jsonResponse(404, null)); }
    if (transport.apiStatus) {
      return Promise.resolve(jsonResponse(transport.apiStatus, null));
    }
    var name = url.slice("/api/".length);
    var call = API[name];
    if (!call) { return Promise.resolve(jsonResponse(404, null)); }
    var body = {};
    try {
      body = JSON.parse(init.body || "{}");
    } catch (err) {
      return Promise.resolve(jsonResponse(400, null));
    }
    // The bridge's answer settles the fetch, not the other way round: a
    // method that never resolves is a request that never gets a response,
    // which is the daemon during a connect.
    return Promise.resolve(call(bridge, body)).then(function (value) {
      return jsonResponse(200, value);
    });
  };

  return transport;
}

/* Everything the DOM shim does not own: the handful of browser globals app.js
 * reaches for, plus the clock and the transport. */
function makeWindow(doc, clock, options) {
  var search = options.search;
  var storage = {};
  var win = {
    document: doc,
    devicePixelRatio: 1,
    navigator: { clipboard: { writeText: function (text) { win.__clipboard = text; return Promise.resolve(); } } },
    location: {
      href: "http://127.0.0.1:1/" + search,
      protocol: "http:", host: "127.0.0.1:1", pathname: "/", search: search
    },
    // Recorded, not just tolerated: taking the token out of the address bar
    // is a security property, so a test has to be able to see it happen.
    history: {
      replaced: [],
      replaceState: function (state, title, url) {
        win.history.replaced.push(url);
        win.location.search = "";
        win.location.href = "http://127.0.0.1:1" + url;
      }
    },
    sessionStorage: {
      getItem: function (key) {
        return Object.prototype.hasOwnProperty.call(storage, key) ? storage[key] : null;
      },
      setItem: function (key, value) { storage[key] = String(value); },
      removeItem: function (key) { delete storage[key]; },
      __data: storage
    },
    console: { log: function () {}, warn: function () {}, error: function (a, b) { win.__errors.push([a, b]); } },
    __errors: [],
    getComputedStyle: function () {
      // No stylesheet is loaded here, so every custom property reads empty and
      // app.js's cssVar() falls back to "currentColor" -- which is the one
      // path this harness can honestly exercise. See its own comment.
      return { getPropertyValue: function () { return ""; } };
    },
    Event: dom.DomEvent,
    // Node's own, injected: the vm context gets V8's built-ins but no web
    // APIs, and app.js decodes the event stream with a TextDecoder.
    TextDecoder: TextDecoder,
    setTimeout: function (fn, ms) { return clock.setTimeout(fn, ms); },
    clearTimeout: function (id) { clock.clear(id); },
    setInterval: function (fn, ms) { return clock.setInterval(fn, ms); },
    clearInterval: function (id) { clock.clear(id); },
    addEventListener: dom.Element.prototype.addEventListener,
    removeEventListener: dom.Element.prototype.removeEventListener,
    _listeners: {}
  };
  win.window = win;
  win.self = win;
  win.dispatchEvent = function (event) {
    event.target = event.target || win;
    var listeners = win._listeners[event.type];
    if (listeners) {
      listeners.slice().forEach(function (entry) {
        if (entry.once) { win.removeEventListener(event.type, entry.fn); }
        entry.fn.call(win, event);
      });
    }
    return !event.defaultPrevented;
  };
  doc.defaultView = win;
  return win;
}

/* A bridge whose every method is scriptable from the test: how long a call
 * takes to answer, what it answers with, and how many times it was asked.
 * This is what the transport above dispatches /api to -- it stands in for a
 * Python Bridge over a socket, not for the Bridge's logic, which is tested in
 * Python (tests/test_bridge.py).
 *
 * The important knob is `hold`. Over the real daemon, snapshot() is two
 * blocking RPCs on ServiceBackend's single socket, and the daemon serves one
 * request per connection at a time -- so for the whole 5-20 s of a connect()
 * there is no answer at all. hold() is that, exactly: snapshot() returns a
 * promise that does not settle until the test lets it, and so the HTTP
 * request does not answer either.
 */
// bridge.device_log()'s own default answer, when a test does not set
// options.deviceLog / bridge.deviceLogResult: no entries, code 0 -- the same
// shape backend.log_block() gives a device with an empty logbook.
function emptyDeviceLog(deviceId) {
  return {
    ok: true,
    result: { deviceId: deviceId, lines: [], moreData: false, startIndex: "0", endIndex: "0",
             code: 0, message: "" }
  };
}

function makeBridge(options) {
  options = options || {};
  var held = [];
  var heldStats = [];
  var heldDeviceLog = [];
  var bridge = {
    calls: { snapshot: 0, stats: 0, logs: 0, steps: 0, connect: 0, disconnect: 0, login: 0,
            device_log: 0, add_device_log: 0, log_categories: 0 },
    snapshotValue: options.snapshot || null,
    statsValue: options.stats || null,
    deviceLogResult: options.deviceLog || null,
    addDeviceLogResult: options.addDeviceLog || null,
    logCategoriesResult: options.logCategories || null,
    steps: function () { bridge.calls.steps++; return Promise.resolve(options.steps || STEPS.slice()); },
    logs: function () { bridge.calls.logs++; return Promise.resolve({ ok: true, rows: options.logs || [] }); },
    snapshot: function () {
      bridge.calls.snapshot++;
      if (!bridge.holding) { return Promise.resolve(bridge.snapshotValue); }
      return new Promise(function (resolve) { held.push(resolve); });
    },
    stats: function () {
      bridge.calls.stats++;
      if (!bridge.holdingStats) { return Promise.resolve({ ok: true, result: bridge.statsValue }); }
      // stats() blocks too, and for a reason that has nothing to do with a
      // connect: stats.probe_rtt runs a ping, which takes about a second to
      // give up on a gateway that is not answering.
      return new Promise(function (resolve) { heldStats.push(resolve); });
    },
    status: function () { return Promise.resolve({ ok: true, result: null }); },
    fleet: function () { return Promise.resolve({ ok: true, rows: [] }); },
    connect: function (id) {
      bridge.calls.connect++;
      bridge.connectedId = id;
      return Promise.resolve(bridge.connectResult || { ok: true });
    },
    disconnect: function () {
      bridge.calls.disconnect++;
      return Promise.resolve(bridge.disconnectResult || { ok: true });
    },
    login: function (account, user, password, smsCode, sendSms) {
      bridge.calls.login++;
      bridge.lastLogin = { account: account, user: user, password: password,
                           smsCode: smsCode, sendSms: sendSms };
      return Promise.resolve(bridge.loginResult || { ok: true });
    },
    get_settings: function () { return Promise.resolve({ ok: true, settings: bridge.settings || {} }); },
    set_settings: function (patch) { bridge.savedSettings = patch; return Promise.resolve({ ok: true, settings: patch }); },

    // The per-device logbook (see bridge.py's own device_log/add_device_log/
    // log_categories). deviceLogIds records every id device_log() was ever
    // called with, in order -- what a test checking "one fetch per expand,
    // not per row" actually asserts on.
    deviceLogIds: [],
    device_log: function (deviceId, limit) {
      bridge.calls.device_log++;
      bridge.lastDeviceLogId = deviceId;
      bridge.deviceLogIds.push(deviceId);
      if (bridge.holdingDeviceLog) {
        return new Promise(function (resolve) { heldDeviceLog.push(resolve); });
      }
      var value = typeof bridge.deviceLogResult === "function"
        ? bridge.deviceLogResult(deviceId, limit) : bridge.deviceLogResult;
      return Promise.resolve(value || emptyDeviceLog(deviceId));
    },
    add_device_log: function (deviceId, message, categories) {
      bridge.calls.add_device_log++;
      bridge.lastNote = { deviceId: deviceId, message: message, categories: categories };
      var value = typeof bridge.addDeviceLogResult === "function"
        ? bridge.addDeviceLogResult(deviceId, message, categories) : bridge.addDeviceLogResult;
      return Promise.resolve(value || {
        ok: true,
        result: { written: true, deviceId: deviceId, message: message, categories: categories || [] }
      });
    },
    log_categories: function () {
      bridge.calls.log_categories++;
      return Promise.resolve(bridge.logCategoriesResult || { ok: true, categories: [] });
    },

    // -- the knobs -------------------------------------------------------
    holding: false,
    holdingStats: false,
    holdingDeviceLog: false,
    holdDeviceLog: function () { bridge.holdingDeviceLog = true; },
    releaseDeviceLog: function () {
      bridge.holdingDeviceLog = false;
      var waiting = heldDeviceLog.splice(0, heldDeviceLog.length);
      waiting.forEach(function (resolve) {
        var value = typeof bridge.deviceLogResult === "function"
          ? bridge.deviceLogResult() : bridge.deviceLogResult;
        resolve(value || emptyDeviceLog(bridge.lastDeviceLogId));
      });
    },
    hold: function () { bridge.holding = true; },
    /* Lets every held snapshot() answer, with whatever snapshotValue is by
     * then -- the daemon's reply always reflects the state at the moment it
     * finally got round to the request, never the moment it was sent. */
    release: function () {
      bridge.holding = false;
      var waiting = held.splice(0, held.length);
      waiting.forEach(function (resolve) { resolve(bridge.snapshotValue); });
    },
    releaseStats: function () {
      bridge.holdingStats = false;
      var waiting = heldStats.splice(0, heldStats.length);
      waiting.forEach(function (resolve) { resolve({ ok: true, result: bridge.statsValue }); });
    },
    heldCount: function () { return held.length; },
    heldStatsCount: function () { return heldStats.length; }
  };
  return bridge;
}

var STEPS = ["endpoint", "tunnel", "registered", "device", "route"];

// backend.idle_status()
function idleStatus() {
  return {
    state: "idle", device: null, gateway: null, ifname: null, vpnIp: null,
    routes: [], routeMode: "none", conflict: null, since: null
  };
}

// stats.idle_stats()
function idleStats() {
  return {
    ifname: null, rxBytes: null, txBytes: null, rxPackets: null, txPackets: null,
    rxDropped: null, txDropped: null, rxRate: null, txRate: null, rtt: null, loss: null
  };
}

// bridge.Bridge.snapshot()'s own shape.
function snapshot(over) {
  var base = {
    ok: true,
    serviceOk: true,
    backendKind: "FakeBackend",
    loggedIn: true,
    account: "test-account",
    user: "test-user",
    state: "idle",
    status: idleStatus(),
    stats: idleStats(),
    fleet: [],
    deviceCount: 0,
    steps: STEPS.slice()
  };
  Object.keys(over || {}).forEach(function (key) { base[key] = over[key]; });
  if (base.fleet && base.deviceCount === 0) { base.deviceCount = base.fleet.length; }
  return base;
}

function device(over) {
  var row = {
    id: "1001", name: "Boulangerie Lambert", description: "chaufferie",
    sn: "2118-0001-42", status: "online", lanIp: "192.168.120.10",
    subnetMask: "255.255.255.0", vpnIp: null,
    // backend.fleet_rows()'s own defaults: unconfirmed-populated (see
    // CLAUDE.md/task notes on lastStatusDate) and "nobody else holds this".
    lastSeen: null, connectedUsers: []
  };
  Object.keys(over || {}).forEach(function (key) { row[key] = over[key]; });
  return row;
}

// session.Event, as bridge.py hands it to the front end.
function event(step, status, message, detail) {
  return { step: step, status: status, message: message || "", detail: detail || "" };
}

/* Drains the microtask queue. Every bridge call in app.js is a promise chain
 * several links long, and setImmediate is a macrotask: scheduling one and
 * waiting for it guarantees every microtask queued before it has run. Several
 * times over, because a then() can queue another then() -- and an event now
 * arrives through the stream reader, which is two more links again. */
function flush() {
  var chain = Promise.resolve();
  for (var i = 0; i < 6; i++) {
    chain = chain.then(function () {
      return new Promise(function (resolve) { setImmediate(resolve); });
    });
  }
  return chain;
}

/* Builds the page, runs app.js, and starts it the way a browser would
 * (DOMContentLoaded). Returns everything a test needs to poke at it.
 *
 *   options.bridge    -- what /api dispatches to (see makeBridge)
 *   options.token     -- the capability token the transport will accept
 *   options.search    -- the URL's query string; defaults to "?t=<token>",
 *                        which is how the server opens the browser
 *   options.transport -- a ready-made transport, to share one across loads
 *   options.start     -- false to stop before DOMContentLoaded
 */
function load(options) {
  options = options || {};
  var token = options.token === undefined ? TOKEN : options.token;
  var bridge = options.bridge || makeBridge({ snapshot: snapshot() });
  var search = options.search === undefined
    ? (token ? "?t=" + token : "") : options.search;

  var doc = dom.makeDocument(readWeb("index.html"));
  var clock = new dom.Clock();
  var win = makeWindow(doc, clock, { search: search });
  var transport = options.transport || makeTransport(bridge, { token: TOKEN });
  win.fetch = transport.fetch;
  vm.createContext(win);

  vm.runInContext(readWeb("app.js"), win, { filename: "app.js" });

  var app = {
    win: win,
    doc: doc,
    clock: clock,
    bridge: bridge,
    transport: transport,
    el: function (id) { return doc.getElementById(id); },
    text: function (id) { var found = doc.getElementById(id); return found ? found.textContent : null; },
    all: function (selector) { return doc.querySelectorAll(selector); },
    one: function (selector) { return doc.querySelector(selector); },
    /* One event, delivered the way the daemon delivers one: as an SSE frame
     * on the open /events stream, parsed by app.js itself. */
    emit: function (evt) { return transport.emit(evt); },
    flush: flush,
    /* The card as three plain strings, which is all any assertion here needs:
     * what kind of card it is, its headline, and the step counter. */
    card: function () {
      var card = doc.getElementById("card");
      var headline = card.querySelector(".card-headline");
      var meta = card.querySelector(".card-meta");
      return {
        kind: card.dataset.card,
        headline: headline ? headline.textContent : "",
        meta: meta ? meta.textContent : "",
        steps: card.querySelectorAll(".step").map(function (item) {
          return {
            state: item.dataset.step,
            label: item.querySelector(".step-label").textContent,
            message: item.querySelector(".step-msg").textContent
          };
        }),
        actions: card.querySelectorAll("[data-action]").map(function (button) {
          return button.dataset.action + ":" + button.textContent + (button.disabled ? ":disabled" : "");
        })
      };
    }
  };

  if (options.start !== false) {
    doc.dispatchEvent(new dom.DomEvent("DOMContentLoaded", { bubbles: true }));
    return flush().then(function () { return app; });
  }
  return Promise.resolve(app);
}

module.exports = {
  STEPS: STEPS,
  makeWindow: makeWindow,
  TOKEN: TOKEN,
  TOKEN_HEADER: TOKEN_HEADER,
  WEB_DIR: WEB_DIR,
  device: device,
  event: event,
  flush: flush,
  idleStats: idleStats,
  idleStatus: idleStatus,
  load: load,
  makeBridge: makeBridge,
  makeTransport: makeTransport,
  readWeb: readWeb,
  snapshot: snapshot
};

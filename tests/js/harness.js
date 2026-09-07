"use strict";

/* Loads catchfree/gui/web/*.js into a fake page and hands the test a handle on it.
 *
 * The scripts are plain <script> files, not modules -- deliberately: they load
 * from file:// inside a webview with no build step. So they are run in a
 * node:vm context whose global IS the window object, exactly as a browser
 * would. That has one useful consequence for testing: every top-level `var`
 * and `function` in app.js becomes a property of that context, so a test can
 * call render(), read ui, or drive requestConnect() directly, with no exports
 * added to the shipped file for the tests' benefit.
 */

var fs = require("fs");
var path = require("path");
var vm = require("vm");

var dom = require("./dom.js");

var WEB_DIR = path.join(__dirname, "..", "..", "catchfree", "gui", "web");

function readWeb(name) {
  return fs.readFileSync(path.join(WEB_DIR, name), "utf8");
}

/* Everything the DOM shim does not own: the handful of browser globals app.js
 * and mock-bridge.js reach for, plus the clock. */
function makeWindow(doc, clock, search) {
  search = search || "";
  var win = {
    document: doc,
    devicePixelRatio: 1,
    navigator: { clipboard: { writeText: function (text) { win.__clipboard = text; return Promise.resolve(); } } },
    // search is load-bearing, not decoration: ?mock=1 is the ONLY thing that
    // loads the browser fixture, in app.js and in mock-bridge.js both.
    location: { href: "file:///index.html" + search, protocol: "file:", search: search },
    console: { log: function () {}, warn: function () {}, error: function () {} },
    getComputedStyle: function () {
      // No stylesheet is loaded here, so every custom property reads empty and
      // app.js's cssVar() falls back to "currentColor" -- which is the one
      // path this harness can honestly exercise. See its own comment.
      return { getPropertyValue: function () { return ""; } };
    },
    Event: dom.DomEvent,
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
 *
 * The important knob is `holdSnapshot`. Over the real daemon, snapshot() is
 * two blocking RPCs on ServiceBackend's single socket, and the daemon serves
 * one request per connection at a time -- so for the whole 5-20 s of a
 * connect() there is no answer at all. holdSnapshot(true) is that, exactly:
 * snapshot() returns a promise that does not settle until the test lets it.
 */
function makeBridge(options) {
  options = options || {};
  var held = [];
  var heldStats = [];
  var bridge = {
    calls: { snapshot: 0, stats: 0, logs: 0, steps: 0, connect: 0, disconnect: 0, login: 0 },
    snapshotValue: options.snapshot || null,
    statsValue: options.stats || null,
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
    connect: function (id) {
      bridge.calls.connect++;
      bridge.connectedId = id;
      return Promise.resolve(bridge.connectResult || { ok: true });
    },
    disconnect: function () {
      bridge.calls.disconnect++;
      return Promise.resolve(bridge.disconnectResult || { ok: true });
    },
    login: function () { bridge.calls.login++; return Promise.resolve(bridge.loginResult || { ok: true }); },
    get_settings: function () { return Promise.resolve({ ok: true, settings: bridge.settings || {} }); },
    set_settings: function (patch) { bridge.savedSettings = patch; return Promise.resolve({ ok: true, settings: patch }); },

    // -- the knobs -------------------------------------------------------
    holding: false,
    holdingStats: false,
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
    subnetMask: "255.255.255.0", vpnIp: null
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
 * waiting for it guarantees every microtask queued before it has run. Twice,
 * because a then() can queue another then(). */
function flush() {
  return new Promise(function (resolve) { setImmediate(resolve); })
    .then(function () { return new Promise(function (resolve) { setImmediate(resolve); }); })
    .then(function () { return new Promise(function (resolve) { setImmediate(resolve); }); });
}

/* Builds the page, runs the scripts, and starts the app the way a browser
 * would (DOMContentLoaded). Returns everything a test needs to poke at it.
 *
 *   options.search  -- the URL's query string, e.g. "?mock=1". Empty by
 *                      default, which is what a pywebview window has.
 *   options.bridge  -- installed as window.catchfree before any script runs,
 *                      standing in for a host that had one ready.
 *   options.scripts -- which of catchfree/gui/web's scripts to run. By
 *                      default: whichever ones index.html itself references,
 *                      read out of the parsed markup rather than hard-coded
 *                      here. That is deliberate. index.html used to load
 *                      mock-bridge.js ahead of app.js, and a harness with
 *                      ["app.js"] written into it could not have seen that --
 *                      it would have been testing a page nobody ships.
 */
function scriptsIn(doc) {
  return doc.querySelectorAll("script").map(function (element) {
    return element.getAttribute("src");
  }).filter(Boolean);
}

function load(options) {
  options = options || {};
  var doc = dom.makeDocument(readWeb("index.html"));
  var clock = new dom.Clock();
  var win = makeWindow(doc, clock, options.search);
  vm.createContext(win);

  /* What the browser does with a <script src> app.js appends to the head:
   * fetch it from the same directory and run it in this page's context.
   * Only the web directory's own files are reachable, and only by base name. */
  doc.loadScript = function (element) {
    var src = path.basename(String(element.getAttribute("src")));
    vm.runInContext(readWeb(src), win, { filename: src });
  };

  if (options.bridge) { win.catchfree = options.bridge; }
  var scripts = options.scripts || scriptsIn(doc);
  scripts.forEach(function (name) {
    vm.runInContext(readWeb(name), win, { filename: name });
  });

  var app = {
    win: win,
    doc: doc,
    clock: clock,
    bridge: options.bridge || win.catchfree,
    el: function (id) { return doc.getElementById(id); },
    text: function (id) { var found = doc.getElementById(id); return found ? found.textContent : null; },
    all: function (selector) { return doc.querySelectorAll(selector); },
    one: function (selector) { return doc.querySelector(selector); },
    emit: function (evt) { win.catchfreeEvent(evt); },
    flush: flush,
    /* pywebview, arriving late -- which is the only way it ever arrives. The
     * api object is published on window.pywebview and announced with
     * "pywebviewready" some time AFTER the page's own scripts have run and
     * DOMContentLoaded has fired. Everything about the bridge handover that
     * is worth testing is downstream of that ordering. */
    pywebviewReady: function (api) {
      win.pywebview = { api: api };
      win.dispatchEvent(new dom.DomEvent("pywebviewready", { bubbles: false }));
      return flush();
    },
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
  WEB_DIR: WEB_DIR,
  device: device,
  event: event,
  flush: flush,
  idleStats: idleStats,
  idleStatus: idleStatus,
  load: load,
  makeBridge: makeBridge,
  readWeb: readWeb,
  snapshot: snapshot
};

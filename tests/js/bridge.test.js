"use strict";

/* Which bridge the window ends up talking to, and whether it admits it.
 *
 * This file exists because of one shipped bug. index.html loaded
 * mock-bridge.js unconditionally, ahead of app.js, and the fixture decided
 * whether to install itself by asking "is a real bridge here?". Under
 * pywebview the honest answer at that moment is "not yet, ask again later":
 * window.pywebview is published asynchronously. So the fixture won the race,
 * claimed window.catchfree, and app.js -- finding the name already taken --
 * declined to adopt the real bridge when it arrived. The window then showed
 * 280 invented Belgian sites as if they were the user's fleet, with a
 * Connect button on every one of them.
 *
 * Two properties keep that dead, and both are asserted below:
 *   - the fixture cannot load without an explicit ?mock=1, which a webview
 *     URL never has, so there is no second runner to lose a race to;
 *   - whatever the bridge turns out to be, the topbar says so when the data
 *     did not come from Talk2M.
 */

var assert = require("node:assert");
var test = require("node:test");

var dom = require("./dom.js");
var harness = require("./harness.js");

/* A bridge that is recognisably not the fixture: the fixture's fleet is 280
 * Belgian site names, this one is a single row nothing else could invent. */
function realBridge(kind) {
  return harness.makeBridge({
    snapshot: harness.snapshot({
      backendKind: kind || "ServiceBackend",
      account: "real-account",
      user: "real-user",
      fleet: [harness.device({ id: "9001", name: "THE REAL ONE" })]
    })
  });
}

// -- the fixture is opt-in ------------------------------------------------

test("index.html does not load the fixture", function () {
  // The primary defence, and it is a property of the markup rather than of
  // any check that runs at load time: nothing in the shipped page references
  // the file, so under pywebview it is never fetched or evaluated at all.
  assert.doesNotMatch(harness.readWeb("index.html"), /mock-bridge\.js["']/);
});

test("the fixture does not install itself without the opt-in", async function () {
  // The fixture alone, on a URL with no query string -- which is every
  // pywebview window, and every plain browser visit that did not ask.
  var app = await harness.load({ scripts: ["mock-bridge.js"], start: false, search: "" });
  assert.strictEqual(app.win.catchfree, undefined);
  assert.strictEqual(app.win.__mock, undefined);
});

test("the fixture installs only when the URL asks for it", async function () {
  var app = await harness.load({
    scripts: ["mock-bridge.js"], start: false, search: "?mock=1"
  });
  assert.strictEqual(typeof app.win.catchfree, "object");
  assert.strictEqual(typeof app.win.__mock, "object");
});

test("?mock=1 is what loads the fixture, end to end", async function () {
  // No bridge installed and no pywebview: the only way window.catchfree can
  // exist after this is app.js having fetched the fixture itself.
  var app = await harness.load({ search: "?mock=1" });
  assert.strictEqual(typeof app.win.__mock, "object");
  var snapshot = await app.win.catchfree.snapshot();
  assert.strictEqual(snapshot.backendKind, "FakeBackend");
  // ... and the window says out loud that none of it is real.
  assert.strictEqual(app.el("data-mark").hidden, false);
});

test("without the opt-in the page loads no fixture and waits for the bridge",
  async function () {
    var app = await harness.load({});         // no bridge, no pywebview, no ?mock=1
    assert.strictEqual(app.win.catchfree, undefined,
      "nothing may claim window.catchfree before the real bridge arrives");
    assert.strictEqual(app.win.__mock, undefined);
    // Nothing rendered yet, and that is correct: an empty window is the right
    // thing to show while waiting, and a fabricated fleet is not.
    assert.strictEqual(app.doc.body.dataset.surface, "login");
    assert.strictEqual(app.el("fleet-rows").children.length, 0);
  });

// -- the bridge always wins ------------------------------------------------

test("pywebview's bridge is adopted even though it is published late",
  async function () {
    var app = await harness.load({});
    var real = realBridge();
    await app.pywebviewReady(real);

    assert.strictEqual(app.win.catchfree, real,
      "the window must end up on the bridge that opens tunnels, never a fixture");
    // Adopted is not enough -- it has to be the thing the page actually ran
    // on, which is only visible in what got rendered.
    assert.strictEqual(app.doc.body.dataset.surface, "main");
    assert.strictEqual(app.el("fleet-rows").children.length, 1);
    assert.match(app.el("fleet-rows").textContent, /THE REAL ONE/);
  });

test("the fixture cannot outrank a real bridge, opt-in or not", async function () {
  // Belt and braces: the fixture loaded (someone typed ?mock=1) AND pywebview
  // turns up. The daemon still wins; a fixture must never be what a Connect
  // button talks to.
  var app = await harness.load({ search: "?mock=1" });
  assert.strictEqual(typeof app.win.__mock, "object");   // it did load
  var real = realBridge();
  await app.pywebviewReady(real);
  assert.strictEqual(app.win.catchfree, real);
});

test("the fixture refuses to install over a bridge that is already there",
  async function () {
    var bridge = realBridge();
    var app = await harness.load({
      search: "?mock=1", bridge: bridge, scripts: ["mock-bridge.js", "app.js"]
    });
    assert.strictEqual(app.win.catchfree, bridge);
    assert.strictEqual(app.win.__mock, undefined);
  });

// -- fake data says so -----------------------------------------------------

/* The safety net for this whole class of confusion. `catchfree gui --backend
 * fake` is a supported mode and the app can legitimately run on invented
 * data; what it may never do is let that pass for a real fleet. The answer
 * comes from Python -- bridge.snapshot()'s backendKind, which is
 * type(backend).__name__ -- and never from a guess made here. */

function markFor(kind) {
  var snap = harness.snapshot({ account: "a", user: "u" });
  // undefined means "the bridge did not report one at all", which is a
  // different case from "it reported something unrecognised" -- and both
  // have to end up marked.
  if (kind === undefined) { delete snap.backendKind; } else { snap.backendKind = kind; }
  return harness.load({ bridge: harness.makeBridge({ snapshot: snap }) })
    .then(function (app) {
      var mark = app.el("data-mark");
      return { hidden: mark.hidden, text: mark.textContent, app: app };
    });
}

test("fake data is marked in the topbar", async function () {
  var mark = await markFor("FakeBackend");
  assert.strictEqual(mark.hidden, false);
  assert.match(mark.text, /fake data/i);
  assert.match(mark.text, /not a real Talk2M session/i);
  // Nothing dismisses it: no button, no link, nothing focusable inside.
  assert.strictEqual(mark.app.all("#data-mark button").length, 0);
  assert.strictEqual(mark.app.all("#data-mark a").length, 0);
});

test("a real session carries no marker", async function () {
  for (var kind of ["ServiceBackend", "DirectBackend"]) {
    var mark = await markFor(kind);
    assert.strictEqual(mark.hidden, true, kind);
    assert.strictEqual(mark.text, "", kind);
  }
});

test("a backend the front end does not recognise is marked, not assumed real",
  async function () {
    // The default has to be the safe one. A bridge that grows a new backend
    // class must come and say which of the two it is; until it does, the
    // window claims nothing it cannot support.
    for (var kind of ["SomeFutureBackend", "", undefined]) {
      var mark = await markFor(kind);
      assert.strictEqual(mark.hidden, false, String(kind));
    }
  });

test("the marker survives a re-render", async function () {
  // renderDataMark runs inside render(), which runs on every snapshot and
  // every pushed event -- so a connect cannot quietly clear it.
  var bridge = harness.makeBridge({
    snapshot: harness.snapshot({ backendKind: "FakeBackend", account: "a", user: "u" })
  });
  var app = await harness.load({ bridge: bridge });
  app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
  await app.flush();
  assert.strictEqual(app.el("data-mark").hidden, false);
});

// -- the shim's own honesty -------------------------------------------------

test("the DOM shim really does run an appended <script src>", function () {
  // The three tests above that load the fixture through app.js are only
  // worth anything if this shim behaves like a browser here -- and
  // asynchronously, which is the property that made the original bug
  // possible in the first place.
  var doc = dom.makeDocument("<html><head></head><body></body></html>");
  var ran = [];
  doc.loadScript = function (element) { ran.push(element.getAttribute("src")); };
  var script = doc.createElement("script");
  script.src = "mock-bridge.js";
  var loaded = new Promise(function (resolve) {
    script.addEventListener("load", function () { resolve(); });
  });
  doc.head.appendChild(script);
  assert.deepStrictEqual(ran, [], "a <script src> must not run synchronously");
  return loaded.then(function () {
    assert.deepStrictEqual(ran, ["mock-bridge.js"]);
  });
});

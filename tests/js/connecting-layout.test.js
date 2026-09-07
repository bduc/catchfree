"use strict";

/* Why every column of the connecting checklist starts in the same place on
 * every row.
 *
 * The identical defect fixed for the fleet table in 420197b, on a five-row
 * list instead of a 280-row one: `.step` is display:grid, so each of the
 * five <li class="step"> is its own separate grid, and there is no shared
 * table to hang column widths on. Only one thing makes five separate grids
 * agree on where a column starts: every track is a fixed length or an fr
 * share, never `auto` or any other content-sized keyword, and the list is
 * written once (as a single `.step { grid-template-columns: ... }` rule that
 * every row reads).
 *
 * Unlike the fleet, there is no --t- / --w- two-layer indirection here and no
 * second test for "no display:contents" -- there is no optional column to
 * switch on and off (the five steps and three columns are always all
 * present, from session.STEPS), and fleet-layout.test.js's own
 * "no display:contents anywhere" assertion already covers this whole file.
 *
 * This file cannot pin the pixels -- tests/js/dom.js has no layout engine, so
 * getBoundingClientRect() here returns whatever a test put there. The
 * rendered offsets were measured in headless Chromium against the real
 * server instead (see the task report): dot/label/message cells landed at
 * 41 / 63 / 259px on every one of the five rows, at every stage of a connect
 * (idle, mid-flight, done-with-result-text, and on failure) -- identical
 * throughout. What follows is what that measurement rests on.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

// -- reading style.css ---------------------------------------------------

function stylesheet() {
  return harness.readWeb("style.css").replace(/\/\*[\s\S]*?\*\//g, "");
}

function rules(css) {
  var out = [];
  var re = /([^{}]+)\{([^{}]*)\}/g;
  var found;
  while ((found = re.exec(css)) !== null) {
    out.push({ selector: found[1].trim(), body: found[2] });
  }
  return out;
}

function declarationsOf(body, property) {
  var out = [];
  var re = new RegExp("(^|[;\\s])" + property + "\\s*:([^;]*)(;|$)", "g");
  var found;
  while ((found = re.exec(body)) !== null) { out.push(found[2].trim()); }
  return out;
}

function customProperties(css) {
  var props = {};
  var re = /(--[\w-]+)\s*:([^;]*)(;|$)/g;
  var found;
  while ((found = re.exec(css)) !== null) {
    var name = found[1];
    if (!props[name]) { props[name] = []; }
    props[name].push(found[2].trim());
  }
  return props;
}

// A track whose size cannot depend on what is in it: a fixed length, or a
// share of what is left over with its content-based minimum switched off.
var FIXED_TRACK = /^\d+(\.\d+)?px$/;
var SHARE_TRACK = /^minmax\(\s*0\s*,\s*\d+(\.\d+)?fr\s*\)$/;

// .step itself -- not .step-label, .step-msg or any other .step-* cell.
function isStepSelector(selector) {
  return /\.step(?![\w-])/.test(selector);
}

// -- 1. the tracks -------------------------------------------------------

test("the checklist declares its columns exactly once", function () {
  var found = rules(stylesheet()).filter(function (rule) {
    return isStepSelector(rule.selector)
      && declarationsOf(rule.body, "grid-template-columns").length;
  });
  assert.strictEqual(found.length, 1, "one grid-template-columns for the whole checklist");
  assert.strictEqual(found[0].selector, ".step");
});

test("no checklist column is sized by a row's own content", function () {
  // THE regression test for the wobble described in the task: a track of
  // `auto` (or min-content, max-content, fit-content) sizes to the content of
  // the row it is in, so a row whose label is "Tunnel up" and a row whose
  // label is "Talk2M sees the tunnel" disagree about where their message
  // column starts -- exactly what made the checklist jitter while connecting.
  var css = stylesheet();
  var props = customProperties(css);
  var rule = rules(css).filter(function (r) {
    return isStepSelector(r.selector) && declarationsOf(r.body, "grid-template-columns").length;
  })[0];
  var value = declarationsOf(rule.body, "grid-template-columns")[0];

  var names = value.match(/var\(\s*(--[\w-]+)\s*\)/g) || [];
  assert.strictEqual(names.length, 2,
    "the dot and the label are named tokens; the message column is the literal " +
    "minmax(0, 1fr) share, same as .step-msg's own overflow rule expects: " + value);
  assert.match(value, /minmax\(\s*0\s*,\s*1fr\s*\)\s*$/,
    "the message column takes whatever is left, and is the last track: " + value);

  names.forEach(function (reference) {
    var track = /var\(\s*(--[\w-]+)\s*\)/.exec(reference)[1];
    var values = props[track] || [];
    assert.ok(values.length, track + " is declared");
    values.forEach(function (declared) {
      assert.ok(FIXED_TRACK.test(declared) || SHARE_TRACK.test(declared),
        track + " is a fixed length or a minmax(0, Nfr) share, got " + declared);
    });
  });
});

test("--w-step-label is declared once, in :root, as a fixed length", function () {
  var props = customProperties(stylesheet());
  var values = props["--w-step-label"] || [];
  assert.strictEqual(values.length, 1, "declared exactly once");
  assert.match(values[0], FIXED_TRACK);
});

test("--w-step-label fits the widest label STEP_LABELS actually ships", function () {
  // Measured against the object itself, not a remembered number: widen a
  // label in app.js and this test says the column has to grow. --sans is a
  // proportional face (unlike the fleet's mono data columns), so this cannot
  // be an exact per-character formula -- the real rendered width (158px at
  // --fs-small in Chromium, see the task report) is what --w-step-label's own
  // comment in style.css records. This is the cheap, cross-checkable half:
  // a conservative floor of 6px/char (well under any real system-ui glyph
  // average at 12px) still catches the token being slashed by accident.
  var appJs = harness.readWeb("app.js");
  var match = /var STEP_LABELS = \{([\s\S]*?)\};/.exec(appJs);
  assert.ok(match, "STEP_LABELS is still there to read");
  var labels = match[1].match(/"([^"]*)"/g).map(function (s) { return s.slice(1, -1); });
  assert.ok(labels.length >= 5, "found the five labels: " + labels.join(", "));
  var longest = labels.reduce(function (a, b) { return b.length > a.length ? b : a; });

  var px = Number(/^(\d+(?:\.\d+)?)px$/.exec(
    (customProperties(stylesheet())["--w-step-label"] || [])[0]
  )[1]);
  assert.ok(px >= longest.length * 6,
    "--w-step-label (" + px + "px) should comfortably fit \"" + longest + "\"");
});

test(".step-label clips instead of pushing the message column along", function () {
  // Only reachable for a step id STEP_LABELS has no word for (see stepList()
  // in app.js) -- every shipped label already fits inside --w-step-label. But
  // an id this file does not know the wording for is exactly the kind of
  // unbounded content the fleet's own data columns guard against the same
  // way: overflow:hidden here, not a track that grows to match.
  var found = rules(stylesheet()).filter(function (r) {
    return r.selector === ".step-label" && declarationsOf(r.body, "overflow").length;
  });
  assert.strictEqual(found.length, 1);
  assert.match(found[0].body, /overflow:\s*hidden/);
  assert.match(found[0].body, /white-space:\s*nowrap/);
});

// -- 2. every row contributes the same cells, in the same order ----------

function cellsOf(node) {
  var out = [];
  node.childNodes.forEach(function (child) {
    if (child.nodeType === 1) { out.push(child.getAttribute("class") || ""); }
  });
  return out;
}

function fleetApp() {
  return harness.load({
    bridge: harness.makeBridge({
      snapshot: harness.snapshot({ fleet: [harness.device({ id: "1001" })] })
    })
  });
}

test("every step row is built from the same cells in the same order, whatever its state",
  async function () {
    // Deliberately awkward content: a pending step with no message yet, an
    // active one with a long in-progress sentence, done steps whose result
    // text varies wildly in length (an endpoint, an interface+address, a
    // route with an overlap note), and a failed one. Everything that used to
    // make one row's `auto` label column a different width from the next.
    var app = await fleetApp();
    app.bridge.hold();
    app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
    app.emit(harness.event("endpoint", "ok", "client.vpn12.talk2m.com:1194/udp"));
    app.emit(harness.event("tunnel", "start", "Bringing the tunnel up"));
    app.emit(harness.event("tunnel", "ok", "tap0 = 10.219.12.44"));
    app.emit(harness.event("registered", "start", "Waiting for Talk2M to see the tunnel"));
    app.emit(harness.event("registered", "ok", "Talk2M sees the tunnel"));
    app.emit(harness.event("device", "start", "Connecting the device"));
    app.emit(harness.event("device", "fail", "The Ewon is offline."));
    await app.flush();

    var rows = app.all(".steps .step");
    assert.strictEqual(rows.length, harness.STEPS.length);
    var expected = ["dot", "step-label", "step-msg mono", "sr-only"];
    rows.forEach(function (row, i) {
      assert.deepStrictEqual(cellsOf(row), expected, "row " + i + " (" + row.dataset.step + ")");
    });
  });

test("a pending step still carries an (empty) message cell -- never a missing one",
  async function () {
    // A cell dropped for want of content is exactly the fleet's own "a cell
    // is never skipped for want of a value" rule (fleet-layout.test.js): it
    // would pull every column after it one track along, for that row only.
    var app = await fleetApp();
    app.bridge.hold();
    app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
    await app.flush();
    var pendingRows = app.all(".steps .step").filter(function (r) {
      return r.dataset.step === "pending";
    });
    assert.ok(pendingRows.length > 0);
    pendingRows.forEach(function (row) {
      var msg = row.querySelector(".step-msg");
      assert.ok(msg, "the message span exists even with nothing in it");
      assert.strictEqual(msg.textContent, "");
    });
  });

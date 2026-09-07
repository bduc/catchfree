"use strict";

/* Why every column starts in the same place on every row.
 *
 * A .row is a <button> -- one hit target, one accessible name for the whole
 * row -- so each row is its own grid, and there is no shared table to hang
 * column widths on (display:contents on a button would give us one and cost
 * us both). Two things, and only these two, make 280 separate grids agree:
 *
 *   1. every track is a fixed length or an fr share, never `auto` or any
 *      other content-sized keyword, and the list is written ONCE;
 *   2. every row (and the header) contributes exactly the same cells in the
 *      same order, so nothing slides into the wrong track.
 *
 * This file pins both. It cannot pin the third thing -- the pixels -- because
 * tests/js/dom.js is a DOM without a layout engine: getBoundingClientRect()
 * here returns whatever a test put there. The rendered offsets were measured
 * in headless Chromium against the real server instead (see the task report),
 * and the two properties below are what that measurement rests on: break
 * either and the columns wobble again, which is the bug this replaced.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

// -- reading style.css ---------------------------------------------------

/* Comments first: they are full of prose about the very declarations below
 * (`--t-seen: ;` is discussed in one), and a parser that read those as rules
 * would be checking the documentation instead of the stylesheet. */
function stylesheet() {
  return harness.readWeb("style.css").replace(/\/\*[\s\S]*?\*\//g, "");
}

/* Every declaration block as {selector, body}. At-rule wrappers (@media)
 * simply do not match -- their body contains braces -- so what comes out is
 * the flat list of real rules, media queries included. */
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

/* Every value a custom property is ever given, anywhere in the file --
 * a name is declared more than once on purpose here (an optional column's
 * track is empty on .rows and a width on .rows.has-attention), and BOTH
 * values have to be acceptable, not just whichever came last. */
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

function isRowSelector(selector) {
  // .row and .rows-head themselves -- not .row-name, .row-sn and friends.
  return /\.row(?![\w-])/.test(selector) || /\.rows-head(?![\w-])/.test(selector);
}

function px(props, name) {
  var values = props[name] || [];
  assert.strictEqual(values.length, 1, name + " is declared exactly once");
  var match = /^(\d+(?:\.\d+)?)px$/.exec(values[0]);
  assert.ok(match, name + " is a px length, got " + values[0]);
  return Number(match[1]);
}

// -- 1. the tracks -------------------------------------------------------

test("the fleet table declares its columns exactly once", function () {
  // One declaration is not tidiness, it is the safety property: four
  // hand-written lists (last seen on/off x the attention marker on/off) are
  // four places for one of them to drift back to `auto`, and the drift would
  // only show up on a fleet that happened to hit that combination.
  var found = rules(stylesheet()).filter(function (rule) {
    return isRowSelector(rule.selector)
      && declarationsOf(rule.body, "grid-template-columns").length;
  });
  assert.strictEqual(found.length, 1, "one grid-template-columns for the whole table");
  assert.match(found[0].selector, /\.rows-head/,
    "and the header is laid out by the very same tracks as the rows");
});

test("no fleet column is sized by a row's own content", function () {
  // THE regression test for the wobble. A track of `auto` (or min-content,
  // max-content, fit-content) sizes to the content of the row it is in, so a
  // row ending "6 days ago" and a row ending "—" disagree about where their
  // last column starts -- and no two rows in a 280-row list agree at all.
  var css = stylesheet();
  var props = customProperties(css);
  var rule = rules(css).filter(function (r) {
    return isRowSelector(r.selector) && declarationsOf(r.body, "grid-template-columns").length;
  })[0];
  var value = declarationsOf(rule.body, "grid-template-columns")[0];

  // Every track is a var(), so there is exactly one place each width lives.
  var names = value.match(/var\(\s*(--[\w-]+)\s*\)/g) || [];
  assert.ok(names.length >= 5, "the table has its columns");
  assert.strictEqual(value.replace(/var\(\s*--[\w-]+\s*\)/g, "").trim(), "",
    "nothing but var() references: " + value);

  names.forEach(function (reference) {
    var track = /var\(\s*(--[\w-]+)\s*\)/.exec(reference)[1];
    var values = props[track] || [];
    assert.ok(values.length, track + " is declared");
    values.forEach(function (declared) {
      if (declared === "") { return; }        // an optional column, switched off
      var indirect = /^var\(\s*(--[\w-]+)\s*\)$/.exec(declared);
      var resolved = indirect ? (props[indirect[1]] || [])[0] : declared;
      assert.ok(resolved !== undefined, track + " resolves to something");
      assert.ok(FIXED_TRACK.test(resolved) || SHARE_TRACK.test(resolved),
        track + " is a fixed length or a minmax(0, Nfr) share, got " + resolved);
    });
  });
});

test("the row stays a real button -- no display:contents anywhere", function () {
  // The other way to make one grid out of many rows, and the one this design
  // refuses: display:contents on a <button> removes the box, and with it the
  // hit target and (in several engines) the button semantics. A 280-row list
  // whose rows cannot be clicked or announced is not an aligned table.
  assert.doesNotMatch(stylesheet(), /display\s*:\s*contents/);
});

// -- 2. the fixed widths are actually wide enough ------------------------

/* --mono at --fs-small: every monospace stack in that token is a 0.6em face,
 * so a character is 7.2px at 12px. A data column that ellipsised would be
 * worse than a narrow one -- a truncated address, serial or version is not a
 * shorter fact, it is a wrong one (cli.py's format_table draws the same line
 * between prose and data). */
var CHAR = 7.2;

test("the serial column fits a whole Ewon serial", function () {
  // "1904-0031-42" -- YYWW-NNNN-VV, twelve characters.
  assert.ok(px(customProperties(stylesheet()), "--w-sn") >= 12 * CHAR);
});

test("the lan column fits the widest network a row can show", function () {
  // subnetOf() prints network/prefix: "255.255.255.255/32" is 18 characters,
  // and nothing it can produce is longer.
  assert.ok(px(customProperties(stylesheet()), "--w-lan") >= 18 * CHAR);
});

test("the last-seen column fits the longest thing lastSeenText can say",
  async function () {
    // Measured against the function itself rather than a remembered number:
    // widen the ladder's wording and this test says the column has to grow.
    var app = await harness.load({});
    var now = Date.UTC(2026, 8, 6, 12, 0, 0);
    var longest = "";
    function widest(from, to, step) {
      for (var elapsed = from; elapsed <= to; elapsed += step) {
        var said = app.win.lastSeenText(new Date(now - elapsed * 1000).toISOString(), now);
        if (said && said.length > longest.length) { longest = said; }
      }
    }
    // Second by second over the first two hours -- the longest wording in the
    // whole ladder is one second wide ("60 minutes ago", at 3599) and a
    // coarser sweep steps straight over it -- then every half hour to 400 days.
    widest(0, 2 * 3600, 1);
    widest(2 * 3600, 400 * 86400, 1800);
    // 14 characters, first reached at "10 minutes ago" and never exceeded --
    // "60 minutes ago" is the other one, one second wide, at 3599.
    assert.strictEqual(longest.length, 14, "longest wording was " + longest);
    assert.ok(px(customProperties(stylesheet()), "--w-seen") >= longest.length * CHAR,
      "the column has room for " + longest);
  });

// -- 3. every row contributes the same cells -----------------------------

function cellsOf(node) {
  var out = [];
  node.childNodes.forEach(function (child) {
    if (child.nodeType === 1) { out.push(child.getAttribute("class") || ""); }
  });
  return out;
}

/* Deliberately awkward content: a name far longer than its column and one
 * far shorter, a description and none, a serial and none, a last seen and
 * none, held and free, a security update pending and not. Everything that
 * used to make one row's `auto` column a different width from the next. */
function variedFleet() {
  var now = Date.now();
  return [
    harness.device({
      id: "1", name: "Boulangerie Lambert - chaufferie sous-sol, porte 2",
      description: "chaufferie", sn: "2118-0001-42", status: "online",
      lanIp: "192.168.120.10", subnetMask: "255.255.255.0",
      lastSeen: new Date(now - 6 * 86400000).toISOString(),
      connectedUsers: [{ id: 58204, name: "Jan Peeters", isMe: false }],
      firmware: "10.2s0",
      firmwareStatus: { status: 2, statusText: "Security update available",
                        securityUpgradeAvailable: true }
    }),
    harness.device({
      id: "2", name: "A", description: "", sn: null, status: "offline",
      lanIp: "10.0.0.1", subnetMask: "255.0.0.0", lastSeen: null,
      connectedUsers: [], firmware: null,
      firmwareStatus: { status: null, statusText: null, securityUpgradeAvailable: null }
    }),
    harness.device({
      id: "3", name: "OVEN-12", description: "Curing oven, north hall, line 4",
      sn: "2001-0114", status: "unknown", lanIp: "192.168.100.128",
      subnetMask: "255.255.255.128",
      lastSeen: new Date(now - 45000).toISOString(),
      connectedUsers: [{ id: 93841, name: null, isMe: false }],
      firmware: "13.2s0",
      firmwareStatus: { status: 1, statusText: "Up to date", securityUpgradeAvailable: false }
    })
  ];
}

function fleetApp(fleet) {
  return harness.load({
    bridge: harness.makeBridge({ snapshot: harness.snapshot({ fleet: fleet }) })
  });
}

test("every row, and the header, is built from the same cells in the same order",
  async function () {
    // The DOM half of the alignment claim. A cell left out of one row -- an
    // absent serial rendered as nothing rather than a dash, say -- pulls
    // every column after it one track to the left FOR THAT ROW ONLY, which
    // looks exactly like the `auto` wobble and is just as invisible in a
    // review of the source.
    var app = await fleetApp(variedFleet());
    var rowNodes = app.all("#fleet-rows .row");
    assert.strictEqual(rowNodes.length, 3);
    var expected = ["dot", "row-attn", "row-name", "row-note", "row-sn mono",
                    "row-ip mono", "row-seen mono"];
    rowNodes.forEach(function (row) {
      assert.deepStrictEqual(cellsOf(row), expected, row.dataset.id);
    });
    var head = app.one("#fleet-rows .rows-head");
    assert.ok(head, "the header is there");
    assert.strictEqual(cellsOf(head).length, expected.length,
      "one header cell per column, including the two that have no word for it");
  });

test("a cell is never skipped for want of a value -- an absent one is a dash",
  async function () {
    var app = await fleetApp(variedFleet());
    var row = app.one('#fleet-rows .row[data-id="2"]');   // no serial, no last seen
    assert.strictEqual(row.querySelector(".row-sn").textContent, "—");
    assert.strictEqual(row.querySelector(".row-seen").textContent, "—");
    assert.strictEqual(row.querySelector(".row-note").textContent, "");
  });

test("an optional column is on or off for the whole table, never per row",
  async function () {
    // The tracks and the cells have to be switched together: style.css drops
    // a track when .rows loses the class, and app.js drops the matching cell
    // in the same render. One without the other slides the columns.
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa", lastSeen: null, firmwareStatus: null }),
      harness.device({ id: "2", name: "Bbb", lastSeen: null, firmwareStatus: null })
    ]);
    var list = app.el("fleet-rows");
    assert.strictEqual(list.classList.contains("has-last-seen"), false);
    assert.strictEqual(list.classList.contains("has-attention"), false);
    app.all("#fleet-rows .row").forEach(function (row) {
      assert.deepStrictEqual(cellsOf(row),
        ["dot", "row-name", "row-note", "row-sn mono", "row-ip mono"]);
    });
    assert.strictEqual(cellsOf(app.one("#fleet-rows .rows-head")).length, 5);
  });

test("the header appears with the rows and never over an empty list", async function () {
  var app = await fleetApp(variedFleet());
  assert.strictEqual(app.all("#fleet-rows .rows-head").length, 1);
  app.win.__setFilter("nothing matches this");
  await app.flush();
  assert.strictEqual(app.all("#fleet-rows .row").length, 0);
  assert.strictEqual(app.all("#fleet-rows .rows-head").length, 0,
    "a header over nothing is labelling nothing");
  assert.strictEqual(app.el("fleet-empty").hidden, false);
});

// -- 4. the two new columns say what they mean ---------------------------

test("the serial is shown whole, never shortened", async function () {
  var app = await fleetApp(variedFleet());
  assert.strictEqual(
    app.one('#fleet-rows .row[data-id="1"] .row-sn').textContent, "2118-0001-42");
});

test("the security marker is raised by the flag itself and by nothing else",
  async function () {
    var app = await fleetApp(variedFleet());
    var flagged = app.all("#fleet-rows .row-attn").filter(function (cell) {
      return cell.dataset.attn === "true";
    });
    assert.strictEqual(flagged.length, 1);
    assert.strictEqual(flagged[0].closest(".row").dataset.id, "1");
    // ...and it is not colour alone: the row says so in words too, which is
    // all a screen reader gets (aria-label replaces the subtree).
    assert.match(flagged[0].closest(".row").getAttribute("aria-label"),
      /security update available/);
  });

test("an unknown firmware status is not 'no update needed'", async function () {
  // backend._unknown_firmware_status(): all three fields null when the calls
  // never mentioned this device, or were refused outright. A marker there
  // would be a claim; the absence of the whole column is the honest answer.
  var app = await fleetApp([
    harness.device({ id: "1", name: "Aaa",
                     firmwareStatus: { status: null, statusText: null,
                                       securityUpgradeAvailable: null } }),
    // ...and a row from a daemon that predates the key entirely.
    harness.device({ id: "2", name: "Bbb" })
  ]);
  assert.strictEqual(app.el("fleet-rows").classList.contains("has-attention"), false);
  assert.strictEqual(app.all("#fleet-rows .row-attn").length, 0);
});

test("the firmware version itself is in the expanded row, not in 280 of them",
  async function () {
    var app = await fleetApp(variedFleet());
    app.one('#fleet-rows .row[data-id="1"]').click();
    await app.flush();
    var labels = app.all(".row-detail .facts dt").map(function (dt) { return dt.textContent; });
    assert.ok(labels.indexOf("Firmware") !== -1);
    var values = app.all(".row-detail .facts dd").map(function (dd) { return dd.textContent; });
    assert.ok(values.indexOf("10.2s0 · Security update available") !== -1,
      "version and HMS's own wording for its status, in one field");
  });

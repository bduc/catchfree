"use strict";

/* The per-device logbook, inside an expanded fleet row.
 *
 * Talk2M keeps its own permanent log per device, and with ~280 sites in the
 * fleet the one rule that matters most is *when* it is read: on expand, and
 * only on expand -- never for the whole fleet, which is what would happen
 * if this were fetched eagerly for every row. Covers: nothing is fetched
 * until a row expands, exactly one fetch per row that does, the quiet
 * loading state in between, the three outcomes (entries / no entries / a
 * refusal), a refusal never taking the row or the fleet down with it, and
 * that a line is never dropped just because it does not match the expected
 * timestamp grammar.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

function fleetApp(fleet, bridgeOptions) {
  var bridge = harness.makeBridge(Object.assign(
    { snapshot: harness.snapshot({ fleet: fleet }) }, bridgeOptions || {}));
  return harness.load({ bridge: bridge }).then(function (app) {
    app.bridge = bridge;
    return app;
  });
}

function expand(app, id) {
  app.one('#fleet-rows .row[data-id="' + id + '"]').click();
}

// -- when it is fetched --------------------------------------------------

test("nothing is fetched for a fleet with no row expanded, however large",
  async function () {
    var fleet = [];
    for (var i = 0; i < 30; i++) {
      fleet.push(harness.device({ id: String(i), name: "Site " + i }));
    }
    var app = await fleetApp(fleet);
    assert.strictEqual(app.bridge.calls.device_log, 0);
  });

test("expanding a row fetches that device's own log, exactly once",
  async function () {
    var app = await fleetApp([harness.device({ id: "1001", name: "Boulangerie Lambert" })]);
    expand(app, "1001");
    await app.flush();
    assert.strictEqual(app.bridge.calls.device_log, 1);
    assert.deepStrictEqual(app.bridge.deviceLogIds, ["1001"]);
  });

test("a second, unrelated row's fetch never happens just because one row is open",
  async function () {
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa" }),
      harness.device({ id: "2", name: "Bbb" }),
      harness.device({ id: "3", name: "Ccc" })
    ]);
    expand(app, "2");
    await app.flush();
    assert.deepStrictEqual(app.bridge.deviceLogIds, ["2"],
      "only the row that was actually expanded, never its neighbours");
  });

test("collapsing a row and expanding another fetches for each one actually opened, "
  + "never the whole fleet", async function () {
  var app = await fleetApp([
    harness.device({ id: "1", name: "Aaa" }),
    harness.device({ id: "2", name: "Bbb" })
  ]);
  expand(app, "1");
  await app.flush();
  expand(app, "1");   // collapse
  await app.flush();
  expand(app, "2");
  await app.flush();
  assert.deepStrictEqual(app.bridge.deviceLogIds, ["1", "2"]);
});

// -- the quiet loading state ----------------------------------------------

test("a quiet loading state shows immediately, before the fetch answers",
  async function () {
    var app = await fleetApp([harness.device({ id: "1001", name: "Boulangerie Lambert" })]);
    app.bridge.holdDeviceLog();
    expand(app, "1001");
    // Not flushed yet: the fetch is still outstanding, held by the bridge.
    var panel = app.one(".device-log");
    assert.ok(panel, "the panel exists the moment the row opens");
    assert.match(panel.textContent, /loading/i);
    assert.strictEqual(app.all(".device-log-lines").length, 0);
    app.bridge.releaseDeviceLog();
    await app.flush();
    assert.doesNotMatch(app.one(".device-log").textContent, /loading/i);
  });

// -- the three outcomes ----------------------------------------------------

test("entries render newest first, oldest still included", async function () {
  var lines = [
    "2026-08-19T07:41:02 EWONSTATUS:DEV1:eWON Status ONLINE",
    "2026-09-02T06:55:31 ADMINLOG:DEV1:USR77:LOG>firmware left at 13.2s0 on purpose"
  ];
  var app = await fleetApp([harness.device({ id: "1001", name: "Boulangerie Lambert" })], {
    deviceLog: { ok: true, result: { deviceId: "1001", lines: lines, moreData: false,
                                     startIndex: "0", endIndex: "2", code: 0, message: "" } }
  });
  expand(app, "1001");
  await app.flush();
  var items = app.all(".device-log-line");
  assert.strictEqual(items.length, 2);
  // Talk2M hands the block back oldest-first; the panel opens at its own top,
  // so the most recent thing that happened at the site has to be there.
  assert.match(items[0].textContent, /firmware left at 13\.2s0/,
    "the newest entry must be first");
  assert.match(items[1].textContent, /EWONSTATUS/,
    "and the oldest is still shown, just below it");
});

test("a leading ISO timestamp is pulled into its own field, dimmed", async function () {
  var app = await fleetApp([harness.device({ id: "1001" })], {
    deviceLog: { ok: true, result: {
      deviceId: "1001",
      lines: ["2026-08-19T07:41:02 EWONSTATUS:DEV1:eWON Status ONLINE"],
      moreData: false, startIndex: "0", endIndex: "1", code: 0, message: ""
    } }
  });
  expand(app, "1001");
  await app.flush();
  var line = app.one(".device-log-line");
  assert.strictEqual(line.querySelector(".device-log-time").textContent, "2026-08-19T07:41:02");
  assert.strictEqual(line.querySelector(".device-log-text").textContent,
    "EWONSTATUS:DEV1:eWON Status ONLINE");
});

test("a line that does not match the timestamp grammar is never dropped -- "
  + "it renders whole", async function () {
  var oddLines = ["not a log line at all", "", "   "];
  var app = await fleetApp([harness.device({ id: "1001" })], {
    deviceLog: { ok: true, result: { deviceId: "1001", lines: oddLines, moreData: false,
                                     startIndex: "0", endIndex: "3", code: 0, message: "" } }
  });
  expand(app, "1001");
  await app.flush();
  var items = app.all(".device-log-line");
  // Every line Talk2M sent is still a row -- including the ones that are
  // empty or whitespace, because a caller that trims those away would be
  // deciding they are not worth reading, which is not this file's call.
  assert.strictEqual(items.length, 3);
  // Rendered newest-first, so the line Talk2M sent first is the last row.
  var oddest = items[items.length - 1];
  assert.strictEqual(oddest.querySelector(".device-log-time"), null,
    "no timestamp field invented for a line that has none");
  assert.strictEqual(oddest.textContent, "not a log line at all");
});

test("no entries reads as 'no entries yet', not as an error or a blank panel",
  async function () {
    var app = await fleetApp([harness.device({ id: "1001" })], {
      deviceLog: { ok: true, result: { deviceId: "1001", lines: [], moreData: false,
                                       startIndex: "0", endIndex: "0", code: 0, message: "" } }
    });
    expand(app, "1001");
    await app.flush();
    assert.match(app.one(".device-log").textContent, /no entries/i);
    assert.strictEqual(app.all(".device-log-line").length, 0);
    assert.strictEqual(app.one(".device-log .error"), null);
  });

test("a refusal is shown as a refusal, and breaks nothing else about the row or the fleet",
  async function () {
    var app = await fleetApp([
      harness.device({ id: "1001", name: "Boulangerie Lambert", status: "online" }),
      harness.device({ id: "1002", name: "Garage Deprez", status: "online" })
    ], {
      deviceLog: { ok: false, error: { code: "Forbidden", message: "not permitted for this role", hint: "" } }
    });
    expand(app, "1001");
    await app.flush();
    var box = app.one(".device-log .error");
    assert.ok(box, "the refusal is shown in the log panel");
    assert.match(box.textContent, /not permitted for this role/);
    // The row is still expanded and its own controls still work: a refused
    // log read must not disable the Connect button or collapse the row.
    assert.ok(app.one(".row-detail .connect-btn"), "the row's own controls are unaffected");
    assert.strictEqual(app.all("#fleet-rows .row").length, 2, "the rest of the fleet is unaffected");
  });

test("a device_log() that rejects outright degrades to the same refusal reading",
  async function () {
    var app = await fleetApp([harness.device({ id: "1001" })]);
    app.bridge.device_log = function () {
      app.bridge.calls.device_log++;
      return Promise.reject(new Error("network gone"));
    };
    expand(app, "1001");
    await app.flush();
    assert.ok(app.one(".device-log .error"), "a rejected fetch still resolves to a shown refusal");
  });

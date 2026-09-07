"use strict";

/* The note prompt offered on the card after a successful disconnect.
 *
 * eCatcher's own habit, and the feature the user actually asked for: leave a
 * message and a category (from the account's OWN list, never invented) in
 * Talk2M's permanent, unrecoverable log for the site that was just dropped.
 * Everything here is about the two properties that matter more than the
 * form's looks: skipping must be effortless and must write nothing, and a
 * failed write must never discard what was typed, and must never read as a
 * failed disconnect.
 *
 * Covers: the prompt appears only after a REAL disconnect, never after a
 * refused one; Save is inert while the message is blank or whitespace-only;
 * Skip and Escape both write nothing; a failed write keeps the text and
 * offers a retry; and the note is addressed to the device that was actually
 * disconnected, captured before the teardown.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

var STATUS_CONNECTED = {
  state: "connected", device: { id: "1001", name: "Boulangerie Lambert" },
  gateway: "10.219.12.30", ifname: "tap0", vpnIp: "10.219.12.44",
  routes: [], routeMode: "none", conflict: null, since: 1
};

function connectedApp(over) {
  var bridge = harness.makeBridge(Object.assign({
    snapshot: harness.snapshot({
      state: "connected",
      fleet: [harness.device({ id: "1001", name: "Boulangerie Lambert", vpnIp: "10.219.12.44" })],
      status: STATUS_CONNECTED
    })
  }, over || {}));
  return harness.load({ bridge: bridge }).then(function (app) {
    app.bridge = bridge;
    return app;
  });
}

function clickDisconnect(app) {
  app.one('#card [data-action="disconnect"]').click();
}

function type(app, text) {
  var textarea = app.one('[name="note-message"]');
  textarea.value = text;
  textarea.dispatchEvent(new (require("./dom.js").DomEvent)("input", { bubbles: true, target: textarea }));
}

function saveButton(app) { return app.one('[data-note-action="save"]'); }
function skipButton(app) { return app.one('[data-note-action="skip"]'); }

// -- when it appears, and when it does not --------------------------------

test("a successful disconnect offers a note for the device that was just dropped",
  async function () {
    var app = await connectedApp();
    app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
    clickDisconnect(app);
    await app.flush();
    assert.strictEqual(app.doc.body.dataset.state, "idle");
    var prompt = app.one(".note-prompt");
    assert.ok(prompt, "the prompt appears once the card has landed on idle");
    assert.match(prompt.textContent, /Boulangerie Lambert/);
  });

test("a refused disconnect never offers a note -- it is not a failed disconnect to fix",
  async function () {
    var app = await connectedApp();
    app.bridge.disconnectResult = { ok: false, error: { code: "Busy", message: "still tearing down", hint: "" } };
    clickDisconnect(app);
    await app.flush();
    assert.strictEqual(app.one(".note-prompt"), null);
  });

test("the note is addressed to the device that was disconnected, not whatever "
  + "the fleet says now", async function () {
  var app = await connectedApp();
  app.bridge.snapshotValue = harness.snapshot({
    state: "idle",
    // A different device's row could easily be showing by the time the
    // prompt renders (a poll, a fleet refresh) -- the address must come from
    // what was captured before the teardown, not from anything on screen now.
    fleet: [harness.device({ id: "9999", name: "Somewhere Else" })]
  });
  clickDisconnect(app);
  await app.flush();
  type(app, "swapped the battery");
  saveButton(app).click();
  await app.flush();
  assert.strictEqual(app.bridge.lastNote.deviceId, "1001");
  assert.strictEqual(app.bridge.lastNote.message, "swapped the battery");
});

test("no auto-fill: the message field starts empty, never a default line",
  async function () {
    var app = await connectedApp();
    app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
    clickDisconnect(app);
    await app.flush();
    assert.strictEqual(app.one('[name="note-message"]').value, "");
  });

// -- Save is inert while there is nothing to save ---------------------------

test("Save is disabled while the message is empty", async function () {
  var app = await connectedApp();
  app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
  clickDisconnect(app);
  await app.flush();
  assert.strictEqual(saveButton(app).disabled, true);
});

test("Save stays disabled for a whitespace-only message", async function () {
  var app = await connectedApp();
  app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
  clickDisconnect(app);
  await app.flush();
  type(app, "   \n  ");
  assert.strictEqual(saveButton(app).disabled, true);
  assert.strictEqual(app.bridge.calls.add_device_log, 0);
});

test("Save enables the moment there is real text, without a full re-render",
  async function () {
    var app = await connectedApp();
    app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
    clickDisconnect(app);
    await app.flush();
    var textarea = app.one('[name="note-message"]');
    type(app, "swapped the PLC battery");
    assert.strictEqual(saveButton(app).disabled, false);
    // The same <textarea> node, not a rebuilt one -- typing must not cost
    // the field its own identity (and so its focus/cursor position).
    assert.strictEqual(app.one('[name="note-message"]'), textarea);
  });

// -- every path that writes nothing -----------------------------------------

test("Skip writes nothing and closes the prompt", async function () {
  var app = await connectedApp();
  app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
  clickDisconnect(app);
  await app.flush();
  type(app, "this should never be sent");
  skipButton(app).click();
  await app.flush();
  assert.strictEqual(app.bridge.calls.add_device_log, 0);
  assert.strictEqual(app.one(".note-prompt"), null);
});

test("Escape writes nothing and closes the prompt, with text already typed",
  async function () {
    var app = await connectedApp();
    app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
    clickDisconnect(app);
    await app.flush();
    type(app, "this should never be sent either");
    var dom = require("./dom.js");
    app.doc.dispatchEvent(new dom.DomEvent("keydown", { bubbles: true, key: "Escape", target: app.doc.body }));
    await app.flush();
    assert.strictEqual(app.bridge.calls.add_device_log, 0);
    assert.strictEqual(app.one(".note-prompt"), null);
  });

test("starting a new connect while a note prompt is open discards it, unsaved",
  async function () {
    var app = await connectedApp();
    app.bridge.snapshotValue = harness.snapshot({
      state: "idle",
      fleet: [harness.device({ id: "2002", name: "Garage Deprez", status: "online" })]
    });
    clickDisconnect(app);
    await app.flush();
    type(app, "never mind, connecting somewhere else");
    assert.ok(app.one(".note-prompt"), "the prompt was open");
    app.one('#fleet-rows .row[data-id="2002"]').click();
    await app.flush();
    app.one('#fleet-rows .connect-btn').click();
    await app.flush();
    assert.strictEqual(app.bridge.calls.add_device_log, 0);
    assert.strictEqual(app.win.ui.notePrompt, null);
  });

test("clicking elsewhere on the card while the prompt is open does not save it either",
  async function () {
    // Regression guard for the delegated click listener: a click that hits
    // neither [data-action] nor [data-note-action] must fall through to
    // nothing, not to Save.
    var app = await connectedApp();
    app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
    clickDisconnect(app);
    await app.flush();
    type(app, "typed but not submitted");
    app.one(".note-prompt .eyebrow").click();
    await app.flush();
    assert.strictEqual(app.bridge.calls.add_device_log, 0);
    assert.ok(app.one(".note-prompt"), "the prompt is still open");
  });

// -- saving, and a failed save -----------------------------------------------

test("Save writes the typed message and the chosen category, then closes the prompt",
  async function () {
    var app = await connectedApp({ logCategories: { ok: true, categories: ["USERLOG", "ADMINLOG"] } });
    app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
    clickDisconnect(app);
    await app.flush();
    type(app, "swapped the PLC battery (BR2032)");
    var select = app.one('[name="note-category"]');
    assert.ok(select, "the account's own categories are offered");
    select.value = "ADMINLOG";
    var dom = require("./dom.js");
    select.dispatchEvent(new dom.DomEvent("change", { bubbles: true, target: select }));
    saveButton(app).click();
    await app.flush();
    assert.strictEqual(app.bridge.calls.add_device_log, 1);
    assert.deepStrictEqual(app.bridge.lastNote,
      { deviceId: "1001", message: "swapped the PLC battery (BR2032)", categories: ["ADMINLOG"] });
    assert.strictEqual(app.one(".note-prompt"), null, "the prompt closes once it is saved");
  });

test("no categories offered is still a usable form", async function () {
  var app = await connectedApp({ logCategories: { ok: true, categories: [] } });
  app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
  clickDisconnect(app);
  await app.flush();
  assert.strictEqual(app.one('[name="note-category"]'), null);
  type(app, "no category needed for this one");
  saveButton(app).click();
  await app.flush();
  assert.deepStrictEqual(app.bridge.lastNote.categories, []);
});

test("a failed write keeps the typed text on screen and offers a retry",
  async function () {
    var app = await connectedApp();
    app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
    clickDisconnect(app);
    await app.flush();
    type(app, "the note that must not be lost");
    app.bridge.addDeviceLogResult = { ok: false,
      error: { code: "ServiceUnavailable", message: "could not reach Talk2M", hint: "" } };
    saveButton(app).click();
    await app.flush();

    assert.ok(app.one(".note-prompt"), "the prompt is still here to retry from");
    assert.strictEqual(app.one('[name="note-message"]').value, "the note that must not be lost",
      "nothing typed is discarded because a request failed");
    assert.match(app.one(".note-prompt .error").textContent, /could not reach Talk2M/);

    // The retry: Save again, now standing in for a working service.
    app.bridge.addDeviceLogResult = null;
    saveButton(app).click();
    await app.flush();
    assert.strictEqual(app.bridge.calls.add_device_log, 2);
    assert.strictEqual(app.one(".note-prompt"), null, "the retry succeeds and the prompt closes");
  });

test("a disconnect never fails because a note could not be saved -- the tunnel "
  + "is already down by the time the write even runs", async function () {
  var app = await connectedApp();
  app.bridge.snapshotValue = harness.snapshot({ state: "idle", fleet: [] });
  clickDisconnect(app);
  await app.flush();
  // The card is on the plain idle line -- no error box, no "disconnect
  // failed" reading -- regardless of what happens to the note afterwards.
  assert.strictEqual(app.card().kind, "idle");
  assert.strictEqual(app.one("#card .error"), null);
});

"use strict";

/* The connecting checklist, when the daemon cannot answer.
 *
 * THE BUG THESE EXIST FOR: over the real daemon, catchfree.snapshot() is two
 * blocking RPCs on ServiceBackend's ONE socket, and daemon.py's Handler is a
 * serial readline() -> call() loop per connection -- so from the moment
 * connect() is dispatched until it returns, 5 to 20 seconds later, no
 * snapshot() gets an answer. (Measured against a real socket + Service +
 * FakeBackend: a status()+stats() issued 0.4 s into a connect blocked for
 * 2.61 s and returned at the instant connect() returned.) If rendering is
 * gated behind a snapshot, the card shows nothing at all for the entire
 * connect and then jumps straight to "connected".
 *
 * None of this is visible under --backend fake, where the Bridge holds the
 * backend in-process and snapshot() is instant. So the harness holds
 * snapshot() open by hand -- see makeBridge().hold() -- which is the daemon's
 * real behaviour and the only way these tests can see the difference.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

function fleetApp() {
  var bridge = harness.makeBridge({
    snapshot: harness.snapshot({ fleet: [harness.device({ id: "1001" })] })
  });
  return harness.load({ bridge: bridge });
}

// The five session.STEPS, as ConnectSession narrates them.
function walk(app, upTo) {
  var order = harness.STEPS.slice(0, upTo);
  order.forEach(function (step, index) {
    app.emit(harness.event(step, "start", "starting " + step));
    if (index < order.length - 1) { app.emit(harness.event(step, "ok", step + " done")); }
  });
}

test("the checklist advances while snapshot() is blocked", async function () {
  var app = await fleetApp();
  assert.strictEqual(app.card().kind, "idle");

  // From here on the daemon answers nothing: this is the connect window.
  app.bridge.hold();

  app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
  await app.flush();
  var first = app.card();
  assert.strictEqual(first.kind, "connecting",
    "the card must leave idle on the event alone, with no snapshot in hand");
  assert.strictEqual(first.steps.length, harness.STEPS.length,
    "every step is listed, pending ones included");
  assert.strictEqual(first.steps[0].state, "active");
  assert.strictEqual(first.steps[0].message, "Choosing a VPN endpoint");
  assert.strictEqual(first.meta, "0 / 5");
  assert.deepStrictEqual(first.actions, ["disconnect:Cancel"],
    "and Cancel is reachable for the whole connect, not only at the end of it");

  app.emit(harness.event("endpoint", "ok", "client.vpn12.talk2m.com:1194/udp"));
  app.emit(harness.event("tunnel", "start", "Bringing the tunnel up"));
  app.emit(harness.event("log", "info", "TUN/TAP device tap0 opened"));
  await app.flush();
  var second = app.card();
  assert.strictEqual(second.meta, "1 / 5");
  assert.strictEqual(second.steps[0].state, "done");
  assert.strictEqual(second.steps[0].message, "client.vpn12.talk2m.com:1194/udp");
  assert.strictEqual(second.steps[1].state, "active");
  assert.strictEqual(second.steps[2].state, "pending");

  walk(app, 5);
  app.emit(harness.event("route", "ok", "LAN 192.168.120.0/24 routed via tap0"));
  await app.flush();
  assert.strictEqual(app.card().meta, "5 / 5");
  assert.strictEqual(app.bridge.heldCount() > 0, true,
    "and none of that needed the daemon to answer a single snapshot");
});

test("a failing step is red in the checklist before the daemon says anything", async function () {
  var app = await fleetApp();
  app.bridge.hold();
  walk(app, 4);
  app.emit(harness.event("device", "fail", "The Ewon is offline."));
  await app.flush();
  var card = app.card();
  assert.strictEqual(card.steps[3].state, "failed");
  assert.strictEqual(card.steps[3].message, "The Ewon is offline.");
});

test("clicking Connect shows the checklist before the first event arrives", async function () {
  var app = await fleetApp();
  app.one("#fleet-rows .row").click();
  await app.flush();
  // connect() blocks the socket for the whole bring-up; nothing else on it
  // will be answered until it returns.
  app.bridge.hold();
  app.bridge.connectResult = new Promise(function () {});
  app.one("#fleet-rows .connect-btn").click();
  await app.flush();
  var card = app.card();
  assert.strictEqual(card.kind, "connecting");
  assert.strictEqual(card.headline, "Connecting Boulangerie Lambert",
    "named from the row that was clicked, not from a status we cannot read");
  assert.deepStrictEqual(card.actions, ["disconnect:Cancel"]);
});

test("the authoritative snapshot wins once it finally lands", async function () {
  var app = await fleetApp();
  app.bridge.hold();
  walk(app, 5);
  app.emit(harness.event("route", "ok", "LAN 192.168.120.0/24 routed via tap0"));
  await app.flush();
  assert.strictEqual(app.card().kind, "connecting");

  // connect() has returned; the queued snapshot is served with the state as
  // of now, which is the point of asking at all.
  app.bridge.snapshotValue = harness.snapshot({
    state: "connected",
    fleet: [harness.device({ id: "1001", vpnIp: "10.219.12.44" })],
    status: {
      state: "connected", device: { id: "1001", name: "Boulangerie Lambert" },
      gateway: "10.219.12.30", ifname: "tap0", vpnIp: "10.219.12.44",
      routes: ["192.168.120.0/24"], routeMode: "subnet", conflict: null,
      since: Math.floor(Date.now() / 1000)
    }
  });
  app.bridge.release();
  await app.flush();
  var card = app.card();
  assert.strictEqual(card.kind, "connected");
  assert.strictEqual(card.headline, "Boulangerie Lambert");
  assert.strictEqual(app.doc.body.dataset.state, "connected");
});

test("a snapshot older than the click does not drag the card back to idle", async function () {
  var app = await fleetApp();
  app.bridge.hold();
  app.win.refresh();                 // asked while still idle, answered later
  await app.flush();
  app.one("#fleet-rows .row").click();
  await app.flush();
  app.bridge.connectResult = new Promise(function () {});
  app.one("#fleet-rows .connect-btn").click();
  await app.flush();
  assert.strictEqual(app.card().kind, "connecting");

  // The daemon answers the OLD question -- the one asked before the click --
  // and its answer is "idle", which was true when it was asked and is not now.
  app.bridge.release();
  await app.flush();
  assert.strictEqual(app.card().kind, "connecting",
    "a stale answer must not overrule what the front end knows happened after it");
});

test("disconnecting says so at once instead of freezing on the connected card", async function () {
  var app = await fleetApp();
  app.bridge.snapshotValue = harness.snapshot({
    state: "connected",
    fleet: [harness.device({ id: "1001", vpnIp: "10.219.12.44" })],
    status: {
      state: "connected", device: { id: "1001", name: "Boulangerie Lambert" },
      gateway: "10.219.12.30", ifname: "tap0", vpnIp: "10.219.12.44",
      routes: [], routeMode: "none", conflict: null, since: Math.floor(Date.now() / 1000)
    }
  });
  app.win.refresh();
  await app.flush();
  assert.strictEqual(app.card().kind, "connected");

  app.bridge.hold();
  app.bridge.disconnectResult = new Promise(function () {});
  app.one('#card [data-action="disconnect"]').click();
  await app.flush();
  assert.strictEqual(app.card().kind, "disconnecting");
  assert.strictEqual(app.card().headline, "Disconnecting Boulangerie Lambert");
});

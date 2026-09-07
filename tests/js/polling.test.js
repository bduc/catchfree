"use strict";

/* One request at a time, per thing that asks.
 *
 * Nothing in the front end may pile requests onto the bridge without a bound.
 * Two paths could: the 1 Hz stats poll (a timer that fires whether or not the
 * last one has answered) and refresh() (called once per pushed Event, and
 * openvpn writes about ten lines a second during a connect). Both land on
 * ServiceBackend's single socket, and pywebview spawns a thread per js_api
 * call, so an unguarded 20-second connect parks roughly two hundred of them.
 *
 * The guards are the ones login.pending already demonstrates: an in-flight
 * flag on the poll (skip the tick), and coalescing on refresh (collapse the
 * burst into one call now and at most one more after it).
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

function connectedSnapshot() {
  return harness.snapshot({
    state: "connected",
    fleet: [harness.device({ id: "1001", vpnIp: "10.219.12.44" })],
    status: {
      state: "connected", device: { id: "1001", name: "Boulangerie Lambert" },
      gateway: "10.219.12.30", ifname: "tap0", vpnIp: "10.219.12.44",
      routes: ["192.168.120.0/24"], routeMode: "subnet", conflict: null,
      since: Math.floor(Date.now() / 1000)
    }
  });
}

function connectedApp() {
  var bridge = harness.makeBridge({ snapshot: connectedSnapshot() });
  bridge.statsValue = {
    ifname: "tap0", rxBytes: 4096, txBytes: 1024, rxPackets: 12, txPackets: 9,
    rxDropped: 0, txDropped: 0, rxRate: 900, txRate: 300, rtt: 38.2, loss: 0
  };
  return harness.load({ bridge: bridge });
}

test("the stats poll skips a tick while the last one is still outstanding", async function () {
  var app = await connectedApp();
  assert.strictEqual(app.card().kind, "connected");
  assert.strictEqual(app.bridge.calls.stats, 0,
    "the first sample is seeded from the snapshot, not a second round trip");

  // A gateway that has stopped answering: probe_rtt's ping takes about a
  // second to give up, so stats() outlives the tick that asked for it.
  app.bridge.holdingStats = true;
  await app.clock.tick(5000);
  await app.flush();
  assert.strictEqual(app.bridge.calls.stats, 1,
    "five ticks, one request: the poll waits for its own answer");
  assert.strictEqual(app.bridge.heldStatsCount(), 1);

  // Once it answers, the poll picks up again on the next tick.
  app.bridge.releaseStats();
  await app.flush();
  await app.clock.tick(1000);
  await app.flush();
  assert.strictEqual(app.bridge.calls.stats, 2);
});

test("the stats poll stops when the tunnel does", async function () {
  var app = await connectedApp();
  await app.clock.tick(2000);
  await app.flush();
  assert.strictEqual(app.bridge.calls.stats, 2);

  app.bridge.snapshotValue = harness.snapshot({ fleet: [harness.device({ id: "1001" })] });
  app.win.refresh();
  await app.flush();
  assert.strictEqual(app.card().kind, "idle");

  var before = app.bridge.calls.stats;
  await app.clock.tick(5000);
  await app.flush();
  assert.strictEqual(app.bridge.calls.stats, before, "nothing polls an idle tunnel");
});

test("a burst of events collapses into one snapshot, then one more", async function () {
  var bridge = harness.makeBridge({
    snapshot: harness.snapshot({ fleet: [harness.device({ id: "1001" })] })
  });
  var app = await harness.load({ bridge: bridge });
  var settled = bridge.calls.snapshot;      // the one start() already made

  // The connect window: the daemon is inside connect() and answers nothing,
  // while openvpn's pump forwards a line at a time.
  bridge.hold();
  app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
  for (var i = 0; i < 20; i++) {
    app.emit(harness.event("log", "info", "line " + i));
  }
  await app.flush();
  assert.strictEqual(bridge.calls.snapshot - settled, 1,
    "twenty-one events, one outstanding snapshot()");
  assert.strictEqual(app.all("#log-body .log-line").length, 21,
    "and not one line dropped to get there");
  assert.strictEqual(app.card().meta, "0 / 5", "nor one step of the checklist");

  // The answer finally lands. Exactly one follow-up runs, for everything that
  // was collapsed into it -- not one per event that arrived meanwhile.
  bridge.release();
  await app.flush();
  assert.strictEqual(bridge.calls.snapshot - settled, 2);

  await app.flush();
  assert.strictEqual(bridge.calls.snapshot - settled, 2, "and it does not run on");
});

test("coalescing still ends on the truth, not on a dropped update", async function () {
  var bridge = harness.makeBridge({
    snapshot: harness.snapshot({ fleet: [harness.device({ id: "1001" })] })
  });
  var app = await harness.load({ bridge: bridge });
  bridge.hold();
  app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
  await app.flush();

  // The world moves while the first snapshot is still in flight; the answer
  // to it is already stale when it arrives. The coalesced follow-up is what
  // makes that safe -- without it the window would keep the stale fleet.
  bridge.snapshotValue = harness.snapshot({
    fleet: [harness.device({ id: "1001" }), harness.device({ id: "1002", name: "Fromagerie Dubois" })]
  });
  app.emit(harness.event("endpoint", "ok", "client.vpn12.talk2m.com:1194/udp"));
  bridge.release();
  await app.flush();
  assert.strictEqual(app.all("#fleet-rows .row").length, 2);
  assert.strictEqual(app.text("fleet-count"), "2");
});

test("login is refused a second call while one is in flight", async function () {
  var bridge = harness.makeBridge({
    snapshot: harness.snapshot({ loggedIn: false, account: null, user: null })
  });
  var app = await harness.load({ bridge: bridge });
  assert.strictEqual(app.doc.body.dataset.surface, "login");

  var form = app.el("login-form");
  form.elements.account.value = "test-account";
  form.elements.user.value = "test-user";
  form.elements.password.value = "test-password";
  bridge.loginResult = new Promise(function () {});   // never answers

  form.dispatchEvent(new app.win.Event("submit", { bubbles: true, target: form }));
  await app.flush();
  assert.strictEqual(app.el("login-submit").disabled, true);
  form.dispatchEvent(new app.win.Event("submit", { bubbles: true, target: form }));
  app.el("send-sms").click();
  await app.flush();
  assert.strictEqual(bridge.calls.login, 1, "one login() at a time, always");
});

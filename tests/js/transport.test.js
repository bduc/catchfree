"use strict";

/* How the page reaches Python, and what it is allowed to reach it with.
 *
 * This file replaces the one that used to be about which bridge object won a
 * race, because there is no race and no object any more: app.js talks HTTP to
 * catchfree/web/server.py in every environment. What is worth asserting now is
 * the half of the security model that lives in the browser --
 *
 *   - the capability token comes out of the URL exactly once,
 *   - it is taken out of the address bar immediately,
 *   - every request carries it in a HEADER, never a cookie and never a URL,
 *   - a password only ever travels in a POST body,
 *
 * -- plus the event stream that replaced the injected push channel. The
 * server's half of the same model is pinned in tests/test_web_server.py, and
 * server.test.js runs this file's app.js against that server for real.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

function fleetApp(over) {
  return harness.load({
    bridge: harness.makeBridge({
      snapshot: harness.snapshot(over || { fleet: [harness.device()] })
    })
  });
}

function requestsTo(app, url) {
  return app.transport.requests.filter(function (request) { return request.url === url; });
}

// -- the token -------------------------------------------------------------

test("the token comes out of the URL and goes into every request header",
  async function () {
    var app = await fleetApp();
    assert.ok(app.transport.requests.length >= 2, "the page did call the bridge");
    app.transport.requests.forEach(function (request) {
      assert.strictEqual(request.headers[harness.TOKEN_HEADER], harness.TOKEN,
        request.url + " went out without the capability token");
    });
  });

test("the token is taken out of the address bar as soon as it is read", async function () {
  var app = await fleetApp();
  assert.deepStrictEqual(app.win.history.replaced, ["/"],
    "history.replaceState must strip ?t=, so the token cannot end up in "
    + "history, in a bookmark, or in a Referer");
  assert.strictEqual(app.win.location.search, "");
  assert.ok(app.win.location.href.indexOf(harness.TOKEN) === -1);
});

test("the token survives a reload without ever going back into the URL", async function () {
  var app = await fleetApp();
  // The address bar no longer has it (above), so this is the state a reload
  // starts from. sessionStorage is what makes F5 work, and it is not
  // something a browser attaches to a request by itself.
  assert.strictEqual(app.win.location.search, "");
  assert.strictEqual(app.win.sessionStorage.getItem("catchfree.token"), harness.TOKEN);
  assert.strictEqual(app.win.acquireToken(), harness.TOKEN);
  assert.deepStrictEqual(app.win.history.replaced, ["/"], "and nothing was re-written");
});

test("no request carries a cookie, and none asks the browser to send one",
  async function () {
    var app = await fleetApp();
    app.transport.requests.forEach(function (request) {
      assert.strictEqual(request.credentials, "omit", request.url);
      assert.strictEqual(request.headers.Cookie, undefined, request.url);
      assert.strictEqual(request.headers.cookie, undefined, request.url);
    });
    assert.doesNotMatch(harness.readWeb("app.js"), /document\.cookie/);
    // localStorage would outlive the tab and the server that issued the
    // token; sessionStorage is the only storage this page may use.
    assert.doesNotMatch(harness.readWeb("app.js"), /localStorage\s*[.[]/);
  });

test("a page opened without a token gets nothing and says so", async function () {
  // A bookmark of the stripped URL, or a hand-typed one. Every call is
  // refused by the server; what matters is that the window does not render
  // invented state and does leave an explanation behind.
  var app = await harness.load({ search: "", token: "" });
  assert.strictEqual(app.el("fleet-rows").children.length, 0);
  assert.ok(app.win.__errors.length > 0, "a silent blank page would be worse");
  assert.match(String(app.win.__errors[0][0]), /catchfree web/);
});

// -- the calls -------------------------------------------------------------

test("a call is a POST to /api/<method> with a JSON body", async function () {
  var app = await fleetApp();
  var snapshots = requestsTo(app, "/api/snapshot");
  assert.ok(snapshots.length >= 1);
  assert.strictEqual(snapshots[0].method, "POST");
  assert.strictEqual(snapshots[0].headers["Content-Type"], "application/json");
  assert.deepStrictEqual(JSON.parse(snapshots[0].body), {});
});

test("connect names the device in the body, never in the URL", async function () {
  var app = await fleetApp({ fleet: [harness.device({ id: "1001" })] });
  app.one("#fleet-rows .row").click();
  await app.flush();
  app.one("#fleet-rows .connect-btn").click();
  await app.flush();
  var sent = requestsTo(app, "/api/connect");
  assert.strictEqual(sent.length, 1);
  assert.deepStrictEqual(JSON.parse(sent[0].body), { device_id: "1001" });
  assert.strictEqual(app.bridge.connectedId, "1001");
});

test("a password travels in the body and appears in no URL anywhere", async function () {
  var app = await harness.load({
    bridge: harness.makeBridge({
      snapshot: harness.snapshot({ loggedIn: false, account: null, user: null })
    })
  });
  var form = app.el("login-form");
  form.elements.account.value = "test-account";
  form.elements.user.value = "test-user";
  form.elements.password.value = "test-password";
  form.dispatchEvent(new app.win.Event("submit", { bubbles: true, target: form }));
  await app.flush();

  var sent = requestsTo(app, "/api/login");
  assert.strictEqual(sent.length, 1);
  assert.strictEqual(sent[0].method, "POST");
  assert.deepStrictEqual(JSON.parse(sent[0].body), {
    account: "test-account", user: "test-user", password: "test-password",
    sms_code: null, send_sms: false
  });
  app.transport.requests.forEach(function (request) {
    assert.ok(request.url.indexOf("test-password") === -1, request.url);
    assert.ok(request.url.indexOf("?") === -1, "no call may carry a query string");
  });
});

test("an HTTP refusal is not mistaken for an answer", async function () {
  var app = await fleetApp();
  app.transport.apiStatus = 500;
  var refused = false;
  await app.win.refresh().catch(function () { refused = true; });
  assert.strictEqual(refused, true, "a 500 must reject, not resolve as data");
});

// -- the event stream ------------------------------------------------------

test("the page opens one event stream, with the token in a header", async function () {
  var app = await fleetApp();
  var streams = requestsTo(app, "/events");
  assert.strictEqual(streams.length, 1);
  assert.strictEqual(streams[0].method, "GET");
  assert.strictEqual(streams[0].headers[harness.TOKEN_HEADER], harness.TOKEN);
});

test("an event arrives as an SSE frame and paints the card", async function () {
  var app = await fleetApp();
  assert.strictEqual(app.card().kind, "idle");
  // The connect window: the daemon is inside connect() and answers no
  // snapshot, so the frame below is the only thing the card has to go on.
  app.bridge.hold();
  assert.strictEqual(app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint")),
    true, "the stream is open");
  await app.flush();
  assert.strictEqual(app.card().kind, "connecting");
  assert.strictEqual(app.card().steps[0].message, "Choosing a VPN endpoint");
});

test("keep-alive comments are not events", async function () {
  var app = await fleetApp();
  app.transport.ping();
  app.transport.ping();
  await app.flush();
  assert.strictEqual(app.win.ui.logs.length, 0);
  assert.strictEqual(app.card().kind, "idle");
});

test("a frame split across two reads is reassembled", async function () {
  // TCP does not respect frame boundaries, and neither does a browser's
  // reader: this is the case that turns into "JSON.parse of a half object"
  // if the buffering is wrong.
  var app = await fleetApp();
  var stream = app.transport.lastStream();
  stream.push('data: {"step":"tunnel","status":"ok",');
  await app.flush();
  assert.strictEqual(app.win.ui.logs.length, 0, "half a frame is not an event");
  stream.push('"message":"Tunnel up","detail":""}\n\n');
  await app.flush();
  assert.strictEqual(app.win.ui.logs.length, 1);
  assert.strictEqual(app.win.ui.logs[0].message, "Tunnel up");
});

test("two frames in one read are both delivered", async function () {
  var app = await fleetApp();
  var stream = app.transport.lastStream();
  stream.push('data: {"step":"log","status":"info","message":"one","detail":""}\n\n'
    + 'data: {"step":"log","status":"info","message":"two","detail":""}\n\n');
  await app.flush();
  assert.deepStrictEqual(app.win.ui.logs.map(function (e) { return e.message; }),
    ["one", "two"]);
});

test("a stream that ends is reopened, because the server exits without one",
  async function () {
    var app = await fleetApp();
    assert.strictEqual(app.transport.streamOpens, 1);
    app.transport.dropStream();
    await app.flush();
    assert.strictEqual(app.transport.streamOpens, 1, "not instantly, or a dead server spins");
    await app.clock.tick(1000);
    await app.flush();
    assert.strictEqual(app.transport.streamOpens, 2);
    // And the new stream is live.
    app.bridge.hold();
    assert.strictEqual(app.emit(harness.event("endpoint", "start", "again")), true);
    await app.flush();
    assert.strictEqual(app.card().kind, "connecting");
  });

test("a stream that keeps failing is eventually left alone", async function () {
  var app = await fleetApp();
  app.transport.eventsStatus = 403;
  app.transport.dropStream();
  for (var i = 0; i < 40; i++) {
    await app.clock.tick(1000);
    await app.flush();
  }
  assert.ok(app.transport.streamOpens <= 32,
    "an unbounded retry loop against a server that is gone is a busy loop");
});

// -- fake data says so -----------------------------------------------------

/* The safety net for a whole class of confusion, kept from the file this one
 * replaces. `catchfree web --backend fake` is a supported mode and the app can
 * legitimately run on invented data; what it may never do is let that pass for
 * a real fleet. The answer comes from Python -- bridge.snapshot()'s
 * backendKind, which is type(backend).__name__ -- and never from a guess made
 * here. */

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

// -- the service is behind ------------------------------------------------

/* bridge.snapshot()'s own "skew": null when there is nothing to compare
 * (see bridge.py's _skew()), otherwise {stale, message, missing,
 * clientVersion, daemonVersion, relation, buildDiffers}. "stale", "missing",
 * "relation" and "buildDiffers" drive the band -- "message" is cli.py's own
 * terminal-formatted text and is never shown verbatim on the page, so it is
 * deliberately not asserted on here.
 *
 * "relation" is the direction, and the band must not re-derive it: service.py
 * decides it once for every front end. The band used to say "older than this
 * client" unconditionally, which was simply false for a NEWER daemon, and the
 * fix it then offered would have downgraded the service. */

function skewApp(skew) {
  var snap = harness.snapshot({ account: "a", user: "u" });
  snap.skew = skew;
  return harness.load({ bridge: harness.makeBridge({ snapshot: snap }) });
}

test("no skew, no band", async function () {
  var app = await skewApp(null);
  assert.strictEqual(app.el("skew-band").hidden, true);
  assert.strictEqual(app.el("skew-band").textContent, "");
});

test("a bridge that never reports skew at all is treated the same as none",
  async function () {
    // harness.snapshot()'s own base object carries no "skew" key unless a
    // test adds one -- exactly what an older test double, or a future bridge
    // that forgot the field, would look like.
    var snap = harness.snapshot({ account: "a", user: "u" });
    var app = await harness.load({ bridge: harness.makeBridge({ snapshot: snap }) });
    assert.strictEqual(app.el("skew-band").hidden, true);
  });

test("a missing method is named in the band", async function () {
  var app = await skewApp({
    stale: true, missing: ["stats"], clientVersion: "0.2.0", daemonVersion: "0.2.0"
  });
  var band = app.el("skew-band");
  assert.strictEqual(band.hidden, false);
  assert.match(band.textContent, /older than this client/i);
  assert.match(band.textContent, /support: stats/);
});

test("a missing method and a missing fleet key are both named", async function () {
  var app = await skewApp({
    stale: true, missing: ["stats", "lastSeen"],
    clientVersion: "0.2.0", daemonVersion: "0.1.0"
  });
  var text = app.el("skew-band").textContent;
  assert.match(text, /support: stats, lastSeen/);
});

test("a bare version difference with nothing missing still shows the band",
  async function () {
    var app = await skewApp({
      stale: true, missing: [], clientVersion: "0.2.0", daemonVersion: "0.1.0",
      relation: "older"
    });
    var band = app.el("skew-band");
    assert.strictEqual(band.hidden, false);
    assert.match(band.textContent, /older than this client/i);
    assert.match(band.textContent, /0\.1\.0/);
    assert.match(band.textContent, /0\.2\.0/);
  });

test("a NEWER service is not called older, and is not told to reinstall",
  async function () {
    var app = await skewApp({
      stale: true, missing: [], clientVersion: "0.2.0", daemonVersion: "0.3.0",
      relation: "newer"
    });
    var band = app.el("skew-band");
    assert.strictEqual(band.hidden, false);
    assert.match(band.textContent, /NEWER than this client/);
    assert.doesNotMatch(band.textContent, /older than this client/i);
    // Reinstalling from an older checkout downgrades the daemon and drops a
    // tunnel doing it, so the band must not ask for that here.
    assert.doesNotMatch(band.textContent, /Reinstall and restart/i);
    assert.match(band.textContent, /Update the client/i);
  });

test("a build difference with matching versions is named, without a direction",
  async function () {
    // The un-deployed edit: same version string, different bytes. A digest
    // has no order, so the band must not claim one.
    var app = await skewApp({
      stale: true, missing: [], clientVersion: "0.2.0", daemonVersion: "0.2.0",
      relation: "different", buildDiffers: true
    });
    var band = app.el("skew-band");
    assert.strictEqual(band.hidden, false);
    assert.match(band.textContent, /different build of catchfree/);
    assert.doesNotMatch(band.textContent, /older than this client/i);
    assert.doesNotMatch(band.textContent, /NEWER/);
    assert.match(band.textContent, /Reinstall and restart/i);
  });

test("the band never disables anything below it", async function () {
  // Unmissable, not blocking: the fix in CLAUDE.md's ground rules is
  // "reinstall and restart", never "this window stops working".
  var app = await skewApp({
    stale: true, missing: ["stats"], clientVersion: "0.2.0", daemonVersion: "0.2.0"
  });
  var disabled = app.all("#skew-band [disabled]");
  assert.strictEqual(disabled.length, 0);
  assert.strictEqual(app.all("#skew-band button").length, 0);
  assert.strictEqual(app.all("#skew-band a").length, 0);
});

test("the band survives a re-render, like the data mark", async function () {
  var app = await skewApp({
    stale: true, missing: ["stats"], clientVersion: "0.2.0", daemonVersion: "0.2.0"
  });
  app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
  await app.flush();
  assert.strictEqual(app.el("skew-band").hidden, false);
});

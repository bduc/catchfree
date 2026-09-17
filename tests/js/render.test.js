"use strict";

/* The render skeleton, over the real index.html.
 *
 * These are the "does the harness have teeth" tests: existing, deliberate
 * behaviour of app.js that a careless change would break, asserted through
 * the same path a webview takes -- parse the markup, run the script, drive it
 * through window.catchfree and window.catchfreeEvent, read the DOM back.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

function idleApp(over) {
  var bridge = harness.makeBridge({
    snapshot: harness.snapshot(over || { fleet: [harness.device()] })
  });
  return harness.load({ bridge: bridge });
}

test("the idle card collapses to one line", async function () {
  var app = await idleApp();
  var card = app.card();
  assert.strictEqual(card.kind, "idle");
  assert.strictEqual(card.headline, "Not connected");
  assert.strictEqual(card.steps.length, 0, "an idle card draws no checklist");
  assert.strictEqual(card.actions.length, 0, "and offers no action");
  // account, user, N devices -- the answer to "am I on the right account".
  assert.match(card.meta, /test-account/);
  assert.match(card.meta, /1 device$/);
});

test("the main surface is chosen from loggedIn, not guessed from account", async function () {
  var app = await idleApp();
  assert.strictEqual(app.doc.body.dataset.surface, "main");
  assert.strictEqual(app.doc.body.dataset.state, "idle");
  assert.strictEqual(app.text("who"), "test-account / test-user");
  assert.strictEqual(app.el("who").hidden, false);
});

test("a daemon that is not answering blocks every other surface", async function () {
  var app = await idleApp(harness.snapshot({ serviceOk: false }));
  assert.strictEqual(app.doc.body.dataset.surface, "blocked");
});

test("a rediscovered session (loggedIn, identity unknown) goes straight to the fleet",
  async function () {
    // The bug this task fixes: a session the daemon already had before this
    // window opened, for which bridge.py cannot yet say who it belongs to
    // (see bridge.py's snapshot() and app.js's renderWho()). loggedIn true
    // with account/user null must render main, with the fleet, not the
    // login screen.
    var app = await idleApp({
      loggedIn: true, account: null, user: null, fleet: [harness.device()]
    });
    assert.strictEqual(app.doc.body.dataset.surface, "main");
    assert.strictEqual(app.all("#fleet-rows .row").length, 1);
    // Nothing known to show, so the who-line is omitted entirely -- never
    // "null / null", never a bare " / ".
    assert.strictEqual(app.el("who").hidden, true);
    assert.strictEqual(app.text("who"), "");
  });

test("a session with no identity still degrades honestly if only one half is known",
  async function () {
    var app = await idleApp({ loggedIn: true, account: "test-account", user: null });
    assert.strictEqual(app.el("who").hidden, false);
    assert.strictEqual(app.text("who"), "test-account");
  });

test("loggedIn false shows the login screen even if account/user were somehow set",
  async function () {
    // Defensive: bridge.py never sends this combination, but the front end's
    // surface pick must key on loggedIn alone, not fall back to account as a
    // second vote.
    var app = await idleApp({ loggedIn: false, account: "test-account", user: "test-user" });
    assert.strictEqual(app.doc.body.dataset.surface, "login");
  });

// -- credentials at startup: bridge.py's defaultAccount/defaultUser/
// loginError/twoStep, and app.js's applyLoginDefaults() -- see CLAUDE.md's
// "why do I need to log in to the GUI if I have a ~/.catchfree.json".

test("the login screen pre-fills account and user from the snapshot's defaults",
  async function () {
    var app = await idleApp({
      loggedIn: false, defaultAccount: "Acme", defaultUser: "bob"
    });
    assert.strictEqual(app.doc.body.dataset.surface, "login");
    var form = app.el("login-form");
    assert.strictEqual(form.elements.account.value, "Acme");
    assert.strictEqual(form.elements.user.value, "bob");
    // Never a password field filled from anything but a person typing --
    // there is no defaultPassword on the wire at all (see bridge.py's
    // snapshot()), and this asserts the form agrees.
    assert.strictEqual(form.elements.password.value, "");
  });

test("no defaults means the plain, empty login screen, unchanged",
  async function () {
    var app = await idleApp({
      loggedIn: false, defaultAccount: null, defaultUser: null,
      loginError: null, twoStep: null
    });
    var form = app.el("login-form");
    assert.strictEqual(form.elements.account.value, "");
    assert.strictEqual(form.elements.user.value, "");
    assert.strictEqual(app.el("login-error").hidden, true);
    assert.strictEqual(app.el("two-step").hidden, true);
  });

test("a refused auto-login shows the real error on first render, account and user filled in",
  async function () {
    var app = await idleApp({
      loggedIn: false, defaultAccount: "Acme", defaultUser: "bob",
      loginError: { code: "InvalidCredentials",
                   message: "Incorrect account, user or password.",
                   hint: "All three have to match." }
    });
    var form = app.el("login-form");
    assert.strictEqual(form.elements.account.value, "Acme");
    assert.strictEqual(form.elements.user.value, "bob");
    assert.strictEqual(app.el("login-error").hidden, false);
    assert.match(app.el("login-error").textContent, /Incorrect account, user or password\./);
    assert.match(app.el("login-error").textContent, /InvalidCredentials/);
    assert.strictEqual(app.el("two-step").hidden, true);
  });

test("a two-step-required auto-login lands on the two-step prompt, never a generic error",
  async function () {
    var app = await idleApp({
      loggedIn: false, defaultAccount: "Acme", defaultUser: "bob",
      loginError: null,
      twoStep: { primaryPhoneNumberTail: "42", remainingAttemptCount: 3,
                isWrongTwoStepAuthenticationCode: false }
    });
    assert.strictEqual(app.el("two-step").hidden, false);
    assert.match(app.el("two-step-hint").textContent, /ending 42/);
    assert.match(app.el("two-step-hint").textContent, /3 attempts left/);
    assert.strictEqual(app.el("login-error").hidden, true);
  });

test("applyLoginDefaults never overwrites a field a person has already typed into",
  async function () {
    // The pre-fill only ever runs once, off the very first snapshot -- but
    // it is asserted here at the function level too, since that is the
    // actual guarantee (see applyLoginDefaults's own comment: it must not
    // clobber typing even if something calls it again later).
    var app = await idleApp({ loggedIn: false, defaultAccount: "Acme", defaultUser: "bob" });
    var form = app.el("login-form");
    assert.strictEqual(form.elements.account.value, "Acme");
    form.elements.account.value = "typed-over-by-a-person";
    app.win.applyLoginDefaults(harness.snapshot({
      loggedIn: false, defaultAccount: "somebody-else", defaultUser: "someone-else"
    }));
    assert.strictEqual(form.elements.account.value, "typed-over-by-a-person");
  });

test("applyLoginDefaults does nothing once a session is logged in",
  async function () {
    // Defensive: loggedIn true means the main surface is showing and the
    // login form is not even visible; this must not silently populate it in
    // the background regardless.
    var app = await idleApp({ loggedIn: true, defaultAccount: "Acme", defaultUser: "bob" });
    assert.strictEqual(app.doc.body.dataset.surface, "main");
    assert.strictEqual(app.el("login-form").elements.account.value, "");
  });

test("the connected card names the device and reads its facts", async function () {
  var app = await idleApp({
    state: "connected",
    fleet: [harness.device({ vpnIp: "10.219.12.44" })],
    status: {
      state: "connected",
      device: { id: "1001", name: "Boulangerie Lambert" },
      gateway: "10.219.12.30", ifname: "tap0", vpnIp: "10.219.12.44",
      routes: ["192.168.120.0/24"], routeMode: "subnet", conflict: null,
      since: Math.floor(Date.now() / 1000)
    }
  });
  var card = app.card();
  assert.strictEqual(card.kind, "connected");
  assert.strictEqual(card.headline, "Boulangerie Lambert");
  assert.deepStrictEqual(card.actions, ["disconnect:Disconnect"]);
  var facts = app.one("#card .facts").textContent;
  assert.match(facts, /10\.219\.12\.30/);
  assert.match(facts, /tap0/);
  assert.match(facts, /192\.168\.120\.0\/24/);
});

test("the Gateway fact opens the Ewon's own web page", async function () {
  var app = await idleApp({
    state: "connected",
    fleet: [harness.device({ vpnIp: "10.219.12.44" })],
    status: {
      state: "connected",
      device: { id: "1001", name: "Boulangerie Lambert" },
      gateway: "10.219.12.30", ifname: "tap0", vpnIp: "10.219.12.44",
      routes: ["192.168.120.0/24"], routeMode: "subnet", conflict: null,
      since: Math.floor(Date.now() / 1000)
    }
  });
  var links = app.all("#card .facts a");
  assert.strictEqual(links.length, 1, "exactly one fact is a link");
  var link = links[0];
  assert.strictEqual(link.getAttribute("href"), "http://10.219.12.30");
  // The address is still the text, so it can still be read and copied.
  assert.strictEqual(link.textContent, "10.219.12.30");
  // Beside this UI, not instead of it.
  assert.strictEqual(link.getAttribute("target"), "_blank");
  // noopener keeps the device's page off window.opener; noreferrer stops a
  // Referer naming this loopback server reaching a customer's site.
  assert.strictEqual(link.getAttribute("rel"), "noopener noreferrer");
});

test("a gateway that is not a bare IPv4 address is characters, never a link",
  async function () {
    var app = await idleApp({
      state: "connected",
      fleet: [harness.device()],
      status: {
        state: "connected",
        device: { id: "1001", name: "Boulangerie Lambert" },
        gateway: "ewon.example.com", ifname: "tap0", vpnIp: "10.219.12.44",
        routes: [], routeMode: "subnet", conflict: null,
        since: Math.floor(Date.now() / 1000)
      }
    });
    assert.strictEqual(app.all("#card .facts a").length, 0);
    assert.match(app.one("#card .facts").textContent, /ewon\.example\.com/);
  });

test("gatewayUrl answers the same way fleet.py's gateway_url does",
  async function () {
    // The two copies of this rule live in different languages and cannot
    // import each other, so the cases are asserted on both sides -- including
    // the leading-zero one, which Python's ipaddress rejects and a naive
    // regex would wave through. The Python half is
    // tests/test_desktop_fleet.py's GatewayUrlTests.
    //
    // app.win IS the vm context app.js ran in, so every top-level `function`
    // in that file is a property of it -- see harness.js's own header.
    var app = await idleApp();
    var gatewayUrl = app.win.gatewayUrl;
    assert.strictEqual(typeof gatewayUrl, "function");
    assert.strictEqual(gatewayUrl({ gateway: "10.219.12.30" }),
                       "http://10.219.12.30");
    ["ewon.example.com", "fd00::1", "javascript:alert(1)", "10.0.0.1 ; rm -rf /",
     "10.0.0.1/24", "http://10.0.0.1", "10.0.0.256", "010.0.0.1", " 10.0.0.1",
     "", null, undefined, 10, true].forEach(function (value) {
      assert.strictEqual(gatewayUrl({ gateway: value }), "",
                         JSON.stringify(value) + " must not become a link");
    });
    assert.strictEqual(gatewayUrl({}), "");
    assert.strictEqual(gatewayUrl(null), "");
  });

test("a route conflict is amber, not red, and keeps the tunnel's own words", async function () {
  var app = await idleApp({
    state: "connected",
    fleet: [harness.device()],
    status: {
      state: "connected",
      device: { id: "1001", name: "Boulangerie Lambert" },
      gateway: "10.219.12.30", ifname: "tap0", vpnIp: "10.219.12.44",
      routes: ["192.168.120.10/32"], routeMode: "hosts",
      conflict: "192.168.120.0/24", since: Math.floor(Date.now() / 1000)
    }
  });
  assert.strictEqual(app.card().kind, "conflict");
  assert.strictEqual(app.doc.body.dataset.card, "conflict");
  assert.match(app.one("#card .facts").textContent, /192\.168\.120\.0\/24/);
});

test("the fleet filter narrows the rows and says how many are left", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Boulangerie Lambert" }),
    harness.device({ id: "2", name: "Fromagerie Dubois" }),
    harness.device({ id: "3", name: "Garage Deprez", description: "boulangerie next door" })
  ];
  var app = await idleApp({ fleet: fleet });
  assert.strictEqual(app.all("#fleet-rows .row").length, 3);
  assert.strictEqual(app.text("fleet-count"), "3");

  app.win.__setFilter("boulangerie");
  var names = app.all("#fleet-rows .row-name").map(function (n) { return n.textContent; });
  assert.deepStrictEqual(names, ["Boulangerie Lambert", "Garage Deprez"]);
  assert.strictEqual(app.text("fleet-count"), "2 / 3");

  app.win.__setFilter("zzz");
  assert.strictEqual(app.all("#fleet-rows .row").length, 0);
  assert.strictEqual(app.el("fleet-empty").hidden, false, "the empty note shows");
});

test("an offline device cannot be connected, and the button says why", async function () {
  var app = await idleApp({
    fleet: [harness.device({ id: "9", name: "Garage Deprez", status: "offline" })]
  });
  app.one("#fleet-rows .row").click();          // expands the row
  await app.flush();
  var connect = app.one("#fleet-rows .connect-btn");
  assert.ok(connect, "the expanded row offers a Connect button");
  assert.strictEqual(connect.disabled, true);
  assert.match(connect.title, /offline/);
  connect.click();
  await app.flush();
  assert.strictEqual(app.bridge.calls.connect, 0, "and never reaches the daemon");
});

test("connecting a device goes through the bridge exactly once", async function () {
  var app = await idleApp({ fleet: [harness.device({ id: "1001" })] });
  app.one("#fleet-rows .row").click();
  await app.flush();
  app.one("#fleet-rows .connect-btn").click();
  await app.flush();
  assert.strictEqual(app.bridge.calls.connect, 1);
  assert.strictEqual(app.bridge.connectedId, "1001");
});

test("a refused connect is shown with its fault code", async function () {
  var app = await idleApp({ fleet: [harness.device({ id: "1001" })] });
  app.bridge.connectResult = {
    ok: false,
    error: { code: "EwonOffline", message: "The Ewon is offline.", hint: "Power it on." }
  };
  app.one("#fleet-rows .row").click();
  await app.flush();
  app.one("#fleet-rows .connect-btn").click();
  await app.flush();
  var card = app.card();
  assert.strictEqual(card.kind, "failed");
  assert.match(app.one("#card .error").textContent, /The Ewon is offline\./);
  assert.match(app.one("#card .error-code").textContent, /EwonOffline/);
  assert.match(app.one("#card .error-hint").textContent, /Power it on\./);
});

test("the log pane keeps every event and filters by source", async function () {
  var app = await idleApp();
  app.emit(harness.event("endpoint", "start", "Choosing a VPN endpoint"));
  app.emit(harness.event("log", "info", "OpenVPN 2.6.9 x86_64-pc-linux-gnu"));
  await app.flush();
  assert.strictEqual(app.all("#log-body .log-line").length, 2);

  app.all(".log-filters button[data-source]").forEach(function (button) {
    if (button.dataset.source === "openvpn") { button.click(); }
  });
  var lines = app.all("#log-body .log-line").map(function (n) { return n.textContent; });
  assert.deepStrictEqual(lines, ["OpenVPN 2.6.9 x86_64-pc-linux-gnu"]);
});

test("the log pane reads newest first, like the device log and the Qt window",
  async function () {
    // One set of lines had two shapes depending on which front end you
    // opened: oldest-first here, newest-first there. The device log above it
    // was already newest-first in both.
    var app = await idleApp();
    app.emit(harness.event("endpoint", "ok", "first thing that happened"));
    app.emit(harness.event("tunnel", "ok", "second thing that happened"));
    app.emit(harness.event("log", "info", "third thing that happened"));
    await app.flush();
    var lines = app.all("#log-body .log-line").map(function (n) {
      return n.textContent;
    });
    assert.strictEqual(lines.length, 3);
    assert.match(lines[0], /third/, "the newest line is not first");
    assert.match(lines[2], /first/, "the oldest line is not last");
  });

test("a reader scrolled away from the newest line is left where they are",
  async function () {
    // This pane re-renders on every event -- about ten times a second while
    // openvpn talks, which is exactly when someone reads it. Anchored on the
    // BOTTOM because newest-first means an arriving line is prepended: every
    // offset below it shifts, the distance to the end does not.
    var app = await idleApp();
    for (var i = 0; i < 40; i++) {
      app.emit(harness.event("log", "info", "openvpn line " + i));
    }
    await app.flush();
    var body = app.el("log-body");
    body.scrollHeight = 800;
    body.clientHeight = 200;
    body.scrollTop = 500;                 // reading something older
    var fromBottom = body.scrollHeight - body.scrollTop;
    app.emit(harness.event("log", "info", "one more line"));
    await app.flush();
    assert.strictEqual(body.scrollHeight - body.scrollTop, fromBottom,
      "an arriving line moved the reader");
  });

test("a reader at the newest line keeps following it", async function () {
    var app = await idleApp();
    app.emit(harness.event("log", "info", "first"));
    await app.flush();
    var body = app.el("log-body");
    body.scrollTop = 0;                   // newest is the top now
    app.emit(harness.event("log", "info", "second"));
    await app.flush();
    assert.strictEqual(body.scrollTop, 0, "stopped following the newest");
  });

test("the copy report is built from state, never from the login form", async function () {
  var app = await idleApp();
  app.el("login-form").elements.password.value = "hunter2-should-never-leave-this-page";
  app.emit(harness.event("endpoint", "ok", "client.vpn12.talk2m.com:1194/udp"));
  await app.flush();
  var report = app.win.logReport();
  assert.match(report, /^catchfree/);
  assert.match(report, /FakeBackend/);
  assert.match(report, /client\.vpn12\.talk2m\.com/);
  assert.doesNotMatch(report, /hunter2/);
});

test("bytes are formatted the way cli.py formats them", async function () {
  var app = await idleApp();
  assert.strictEqual(app.win.formatBytes(0), "0 B");
  assert.strictEqual(app.win.formatBytes(1023), "1023 B");
  assert.strictEqual(app.win.formatBytes(1024), "1.0 KiB");
  // The unit is chosen on the value already rounded to one decimal, so a
  // magnitude that has spilled into the next unit is never printed.
  assert.strictEqual(app.win.formatBytes(1048575), "1.0 MiB");
  assert.strictEqual(app.win.formatBytes(null), "—");
});

test("only the device we hold a tunnel to is marked connected", async function () {
  /* Regression, found on a real ~280-site account. This used to key off the
   * row's own vpnIp, on the belief that Talk2M fills it in for the connected
   * device and nothing else. It does not -- DeviceConnectionInfos carries a
   * vpnIp for plenty of devices we have no tunnel to -- so most of a real
   * fleet rendered green, each row claiming to be the live connection in a
   * client that holds exactly one. The deleted browser fixture only ever set
   * vpnIp on connect, which is why it looked correct until it met a real
   * account. */
  var fleet = [
    harness.device({ id: "1", name: "Aaa", vpnIp: "10.219.1.1" }),
    harness.device({ id: "2", name: "Bbb", vpnIp: "10.219.1.2" }),
    harness.device({ id: "3", name: "Ccc", vpnIp: "10.219.1.3" })
  ];
  var app = await harness.load({
    bridge: harness.makeBridge({
      snapshot: harness.snapshot({
        fleet: fleet,
        state: "connected",
        status: harness.connectedStatus
          ? harness.connectedStatus({ device: { id: "2", name: "Bbb" } })
          : { state: "connected", device: { id: "2", name: "Bbb" },
              gateway: "10.219.0.1", ifname: "tap0", vpnIp: "10.219.1.2",
              routes: ["192.168.120.0/24"], routeMode: "subnet",
              conflict: null, since: 1 }
      })
    })
  });
  var marked = app.all('#fleet-rows .row[data-connected="true"]');
  assert.strictEqual(marked.length, 1,
    "every row carrying a vpnIp used to be painted as the live connection");
  assert.match(marked[0].getAttribute("aria-label"), /Bbb/);
});

test("no row is marked connected while merely connecting", async function () {
  // Green means "connected" everywhere else in this UI; the card is already
  // amber for connecting, and a green row beside it would contradict it.
  var fleet = [harness.device({ id: "7", name: "Ggg", vpnIp: "10.219.1.7" })];
  var app = await harness.load({
    bridge: harness.makeBridge({
      snapshot: harness.snapshot({
        fleet: fleet,
        state: "connecting",
        status: { state: "connecting", device: { id: "7", name: "Ggg" },
                  gateway: null, ifname: null, vpnIp: null, routes: [],
                  routeMode: "none", conflict: null, since: null }
      })
    })
  });
  assert.strictEqual(app.all('#fleet-rows .row[data-connected="true"]').length, 0);
});

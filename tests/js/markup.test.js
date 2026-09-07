"use strict";

/* What the markup promises.
 *
 * A control in a VPN client is a claim about what the program will do. These
 * tests are about the claims: that no control offers something this branch
 * does not implement, and that the page cannot be made to build a node from a
 * string. Both are cheap to check and expensive to notice by eye.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

function loginApp() {
  return harness.load({
    bridge: harness.makeBridge({
      snapshot: harness.snapshot({ loggedIn: false, account: null, user: null })
    })
  });
}

test("the login form promises no credential persistence", async function () {
  var app = await loginApp();
  assert.strictEqual(app.doc.body.dataset.surface, "login");
  // "Remember" was rendered and never read -- the most misleading thing a
  // control can be in a client that holds a Talk2M password. Storing one is a
  // keyring decision nobody has taken; until it is, the honest UI has no
  // checkbox at all.
  assert.strictEqual(app.one('#login-form [name="remember"]'), null);
  assert.strictEqual(app.all('#login-form [type="checkbox"]').length, 0);
  assert.doesNotMatch(harness.readWeb("index.html"), /remember/i);
  // And nothing is left styling a control that no longer exists.
  assert.doesNotMatch(harness.readWeb("style.css"), /label\.check\b/);
});

test("the UI promises no settings it cannot keep", async function () {
  var app = await loginApp();
  // The settings sheet wrote to ~/.config/catchfree/config.json and nothing
  // ever read it back: openvpn and the Talk2M connection both live in the
  // root daemon, not this process, so an openvpn-path/protocol/host/revision
  // override entered here could never take effect without a daemon protocol
  // change that has not been designed. Same defect as "Remember", above --
  // a control claiming a capability the program does not have -- so it gets
  // the same fix: removed from the UI until it is real. get_settings() and
  // set_settings() stay on Bridge (and on this mock, for contract parity);
  // this test is only about the control, not the API behind it.
  assert.strictEqual(app.one("#open-settings"), null);
  assert.strictEqual(app.one("#settings"), null);
  assert.doesNotMatch(harness.readWeb("index.html"), /id="settings/i);
  // And nothing is left styling a sheet that no longer exists.
  var css = harness.readWeb("style.css");
  assert.doesNotMatch(css, /#open-settings/);
  assert.doesNotMatch(css, /#settings-/);
  assert.doesNotMatch(css, /\.settings-escape\b/);
  assert.doesNotMatch(css, /\.sheet\b/);
});

test("no web asset can build a node from a string", function () {
  // This page runs in a webview with a Python bridge attached: innerHTML is
  // an escalation path, not a formatting shortcut. Every node goes through
  // createElement/textContent -- see app.js's node() helper.
  ["app.js", "mock-bridge.js", "index.html"].forEach(function (name) {
    var source = harness.readWeb(name);
    assert.doesNotMatch(source, /\.innerHTML\s*=/, name);
    assert.doesNotMatch(source, /insertAdjacentHTML/, name);
    assert.doesNotMatch(source, /\bnew Function\b/, name);
    assert.doesNotMatch(source, /[^.\w]eval\s*\(/, name);
  });
});

test("the mock bridge refuses to install over a real one", async function () {
  var bridge = harness.makeBridge({ snapshot: harness.snapshot() });
  var app = await harness.load({
    bridge: bridge,
    scripts: ["mock-bridge.js", "app.js"]
  });
  assert.strictEqual(app.win.catchfree, bridge,
    "installing a fixture over a live bridge would silently disconnect the GUI "
    + "from the daemon that actually opens tunnels");
  assert.strictEqual(app.win.__mock, undefined);
});

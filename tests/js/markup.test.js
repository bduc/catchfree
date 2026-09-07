"use strict";

/* What the markup promises.
 *
 * A control in a VPN client is a claim about what the program will do. These
 * tests are about the claims: that no control offers something this branch
 * does not implement, and that the page cannot be made to build a node from a
 * string. Both are cheap to check and expensive to notice by eye.
 */

var assert = require("node:assert");
var fs = require("node:fs");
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
  // This page has a Python bridge one fetch away, on a socket that can open
  // VPN tunnels: innerHTML is an escalation path, not a formatting shortcut.
  // Every node goes through createElement/textContent -- see app.js's node().
  ["app.js", "index.html"].forEach(function (name) {
    var source = harness.readWeb(name);
    assert.doesNotMatch(source, /\.innerHTML\s*=/, name);
    assert.doesNotMatch(source, /insertAdjacentHTML/, name);
    assert.doesNotMatch(source, /\bnew Function\b/, name);
    assert.doesNotMatch(source, /[^.\w]eval\s*\(/, name);
  });
});

test("the page satisfies the policy the server sends", function () {
  // server.py sends `default-src 'self'` with no unsafe-inline and no
  // external origin. That costs nothing only for as long as the markup
  // stays like this: an inline handler or a CDN font added later would
  // simply not load, and the failure (a dead button, a fallback font) is
  // easy to misread as something else entirely.
  var html = harness.readWeb("index.html");
  assert.doesNotMatch(html, /<script(?![^>]*\ssrc=)/i, "no inline script");
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i, "no inline event handler");
  assert.doesNotMatch(html, /\sstyle\s*=/i, "no inline style attribute");
  assert.doesNotMatch(html, /https?:\/\//, "nothing loaded from another origin");
  assert.doesNotMatch(harness.readWeb("style.css"), /@import|url\(\s*['\"]?https?:/i);
});

test("a device log line containing markup renders as literal text, never a node",
  async function () {
    // The highest-risk text this page has ever shown: free text written by
    // other people, AND by Talk2M itself, on a page with a Python bridge one
    // fetch away that can open VPN tunnels to real machinery. If this line
    // were ever handed to innerHTML, <script> would run and <img onerror>
    // would fire the moment the row opened.
    var hostile = "2026-08-19T07:41:02 USERLOG:DEV1:USR77:LOG><script>window.__pwned = "
      + "true;</script><img src=x onerror=\"window.__pwned = true\">";
    var bridge = harness.makeBridge({
      snapshot: harness.snapshot({
        fleet: [harness.device({ id: "1001", name: "Boulangerie Lambert" })]
      }),
      deviceLog: { ok: true, result: { deviceId: "1001", lines: [hostile], moreData: false,
                                       startIndex: "0", endIndex: "1", code: 0, message: "" } }
    });
    var app = await harness.load({ bridge: bridge });
    app.one('#fleet-rows .row[data-id="1001"]').click();
    await app.flush();

    // Nothing ran: the sandbox's own global was never touched.
    assert.strictEqual(app.win.__pwned, undefined);
    // No script or img element exists anywhere in the log panel -- the text
    // is one text node, not markup that got parsed.
    assert.strictEqual(app.all(".device-log-lines script").length, 0);
    assert.strictEqual(app.all(".device-log-lines img").length, 0);
    var textCell = app.one(".device-log-text");
    assert.ok(textCell, "the line still rendered");
    assert.match(textCell.textContent, /<script>window\.__pwned = true;<\/script>/,
      "the markup survives as literal characters in the text");
  });

test("the fixture is gone, and nothing refers to one", function () {
  // The file this suite used to have a whole test file about: a hand-written
  // second implementation of bridge.py, which raced the real one and won.
  // Deleting it is the point of the move to HTTP -- app.js now calls real
  // Python in every environment -- so the assertion is simply that the web
  // directory holds three files and none of them mentions a stand-in.
  var names = fs.readdirSync(harness.WEB_DIR).sort();
  assert.deepStrictEqual(names, ["app.js", "index.html", "style.css"]);
  ["app.js", "index.html"].forEach(function (name) {
    assert.doesNotMatch(harness.readWeb(name), /mock-bridge/, name);
  });
});

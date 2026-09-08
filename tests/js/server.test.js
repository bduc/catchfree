"use strict";

/* The front end against the REAL server. No stand-in for anything Python.
 *
 * Everything else in this directory drives app.js through a transport written
 * in JavaScript. That is fine for the cases a real server will not produce on
 * demand (a request held open for the length of a connect), and it is exactly
 * the arrangement that hid three integration bugs the last time the whole GUI
 * was verified against a hand-written stand-in. So this file exists to keep
 * that from being the only arrangement:
 *
 *   - `catchfree web --backend fake --no-browser` is started as a subprocess,
 *   - index.html and app.js are FETCHED FROM IT, not read off disk,
 *   - the page runs on node's own fetch against its loopback port,
 *   - and the events come out of Python's own /events stream.
 *
 * What is standing in here is the browser, and only the browser: the DOM shim
 * in dom.js. The rest is the shipped program.
 */

var assert = require("node:assert");
var test = require("node:test");
var child_process = require("node:child_process");
var fs = require("node:fs");
var os = require("node:os");
var path = require("node:path");
var vm = require("node:vm");

var dom = require("./dom.js");
var harness = require("./harness.js");

var ROOT = path.join(__dirname, "..", "..");
var START_TIMEOUT = 20000;

/* Starts the real command and waits for the URL it prints.
 *
 * --foreground: `catchfree web` with no flags backgrounds by default now
 * (forks, detaches, and returns immediately once it is serving), which would
 * make `child` here the parent of the real server rather than the server
 * itself -- wrong for every test below, and specifically wrong for "the
 * server exits on its own when the last client goes away", which watches
 * THIS process exit. --foreground is the attached shape: this spawned child
 * IS the server, for as long as it runs, exactly as every test here assumes.
 *
 * --no-browser is not optional either: without it this would open a window
 * on the screen of whoever is running the suite. --backend fake is what
 * keeps it away from a daemon, an account and any real hardware.
 *
 * XDG_RUNTIME_DIR is pointed at a fresh tempdir so this process's own
 * self-registration (_register_running, part of what makes --foreground
 * reachable by `catchfree web --stop` from elsewhere) neither collides with,
 * nor is refused by, a real `catchfree web` a person running this suite may
 * have up.
 */
function startServer() {
  var runtimeDir = fs.mkdtempSync(path.join(os.tmpdir(), "catchfree-js-tests-"));
  var env = Object.assign({}, process.env, { XDG_RUNTIME_DIR: runtimeDir });
  var child = child_process.spawn(
    "python3",
    ["-m", "catchfree", "--credentials", "/nonexistent", "--backend", "fake",
     "web", "--foreground", "--no-browser"],
    { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"], env: env });

  var out = "";
  var err = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", function (chunk) { err += chunk; });

  return new Promise(function (resolve, reject) {
    var timer = setTimeout(function () {
      child.kill("SIGKILL");
      reject(new Error("the web server did not print a URL in time. stdout=" + out
        + " stderr=" + err));
    }, START_TIMEOUT);
    child.stdout.on("data", function (chunk) {
      out += chunk;
      var found = /(http:\/\/127\.0\.0\.1:(\d+))\/\?t=(\S+)/.exec(out);
      if (!found) { return; }
      clearTimeout(timer);
      resolve({
        child: child,
        origin: found[1],
        port: Number(found[2]),
        token: found[3],
        stdout: function () { return out; },
        stderr: function () { return err; },
        stop: function () {
          child.kill("SIGTERM");
          return new Promise(function (done) {
            child.on("exit", function () {
              fs.rmSync(runtimeDir, { recursive: true, force: true });
              done();
            });
          });
        }
      });
    });
    child.on("error", reject);
    child.on("exit", function (code) {
      clearTimeout(timer);
      fs.rmSync(runtimeDir, { recursive: true, force: true });
      reject(new Error("the web server exited with " + code + ": " + err));
    });
  });
}

/* The page, loaded the way a browser loads it: over HTTP, from the server. */
async function openPage(server) {
  var page = await fetch(server.origin + "/");
  assert.strictEqual(page.status, 200);
  var html = await page.text();
  var scriptResponse = await fetch(server.origin + "/app.js");
  assert.strictEqual(scriptResponse.status, 200);
  var script = await scriptResponse.text();

  var doc = dom.makeDocument(html);
  var clock = new dom.Clock();
  var win = harness.makeWindow(doc, clock, { search: "?t=" + server.token });
  // A browser resolves "/api/snapshot" against the document's own origin;
  // node's fetch has no document, so that one browser behaviour is supplied
  // here. Everything else -- headers, body, streaming -- is node's real fetch
  // talking to a real socket.
  win.fetch = function (url, init) { return fetch(server.origin + url, init); };
  vm.createContext(win);
  vm.runInContext(script, win, { filename: "app.js" });
  doc.dispatchEvent(new dom.DomEvent("DOMContentLoaded", { bubbles: true }));
  return { win: win, doc: doc, clock: clock,
           el: function (id) { return doc.getElementById(id); },
           all: function (selector) { return doc.querySelectorAll(selector); },
           one: function (selector) { return doc.querySelector(selector); } };
}

/* Real HTTP takes real milliseconds; flush() only drains microtasks. */
function waitFor(what, describe) {
  var deadline = Date.now() + 10000;
  return new Promise(function (resolve, reject) {
    (function poll() {
      var got;
      try {
        got = what();
      } catch (err) {
        return reject(err);
      }
      if (got) { return resolve(got); }
      if (Date.now() > deadline) { return reject(new Error("timed out: " + describe)); }
      setTimeout(poll, 20);
    }());
  });
}

test("the shipped page renders the real fleet out of the real bridge", async function (t) {
  var server = await startServer();
  t.after(function () { return server.stop(); });
  var app = await openPage(server);

  await waitFor(function () { return app.doc.body.dataset.surface === "main"; },
    "the main surface, from a snapshot the real Bridge answered");
  await waitFor(function () { return app.all("#fleet-rows .row").length > 0; },
    "fleet rows from backend.FAKE_DEVICES");

  var names = app.all("#fleet-rows .row-name").map(function (n) { return n.textContent; });
  assert.ok(names.length >= 3, "the fake account has a fleet: " + names.join(", "));
  // The topbar has to say this data is not a Talk2M session -- and the answer
  // comes from Python's own backendKind, over the wire, not from anything
  // this test told the page.
  assert.strictEqual(app.el("data-mark").hidden, false);
  assert.match(app.el("data-mark").textContent, /not a real Talk2M session/i);
  // The token left the address bar, in the real page, on the real origin.
  assert.deepStrictEqual(app.win.history.replaced, ["/"]);
  assert.strictEqual(app.win.location.search, "");
});

test("events reach the page over the server's own /events stream", async function (t) {
  var server = await startServer();
  t.after(function () { return server.stop(); });
  var app = await openPage(server);
  await waitFor(function () { return app.all("#fleet-rows .row").length > 0; },
    "the fleet");

  // A connect through the real Bridge, on the real FakeBackend, which emits
  // the five-step sequence as Events -- pushed through Bridge's own bounded
  // queue and pump thread, written as SSE frames by the server, and parsed by
  // app.js's own reader. Nothing in this chain is a test double.
  var row = app.one("#fleet-rows .row");
  row.click();
  await waitFor(function () { return app.one("#fleet-rows .connect-btn"); }, "the button");
  app.one("#fleet-rows .connect-btn").click();

  await waitFor(function () { return app.win.ui.logs.length > 0; },
    "at least one event over /events");
  var steps = app.win.ui.logs.map(function (event) { return event.step; });
  assert.ok(steps.indexOf("endpoint") !== -1, "the connect sequence: " + steps.join(","));
  await waitFor(function () { return app.doc.body.dataset.state === "connected"; },
    "the card following the real session into 'connected'");
  assert.match(app.one("#card .card-headline").textContent, /\S/);

  // And back again, through the same path.
  app.one('#card [data-action="disconnect"]').click();
  await waitFor(function () { return app.doc.body.dataset.state === "idle"; },
    "idle again after a real disconnect");
});

test("the running server refuses what it is supposed to refuse", async function (t) {
  // The Python suite pins each of these against the module directly
  // (tests/test_web_server.py); this is the same set asked of the process a
  // user actually starts, over a socket, with nothing stubbed.
  var server = await startServer();
  t.after(function () { return server.stop(); });

  var noToken = await fetch(server.origin + "/api/snapshot",
    { method: "POST", body: "{}" });
  assert.strictEqual(noToken.status, 403);

  var headers = {};
  headers[harness.TOKEN_HEADER] = server.token;
  var notAMethod = await fetch(server.origin + "/api/close",
    { method: "POST", body: "{}", headers: headers });
  assert.strictEqual(notAMethod.status, 404);

  var traversal = await fetch(server.origin + "/../catchfree/protocol.py");
  assert.strictEqual(traversal.status, 404);

  var index = await fetch(server.origin + "/");
  assert.match(index.headers.get("content-security-policy"), /default-src 'self'/);
  assert.strictEqual(index.headers.get("access-control-allow-origin"), null);
});

test("the server exits on its own when the last client goes away", async function (t) {
  // The rule that keeps a forgotten tab from leaving a process holding a
  // Talk2M password running for days. Driven here with a bare fetch rather
  // than through the page, because "the tab closed" is precisely an aborted
  // request, and AbortController is how node says that.
  var server = await startServer();
  var headers = {};
  headers[harness.TOKEN_HEADER] = server.token;

  var controller = new AbortController();
  var stream = await fetch(server.origin + "/events",
    { headers: headers, signal: controller.signal });
  assert.strictEqual(stream.status, 200);
  assert.strictEqual(stream.headers.get("content-type"), "text/event-stream");

  var exited = new Promise(function (resolve) { server.child.on("exit", resolve); });
  var stillUp = await fetch(server.origin + "/api/snapshot",
    { method: "POST", body: "{}", headers: headers });
  assert.strictEqual(stillUp.status, 200, "a server with a client keeps serving");

  controller.abort();
  // The timer is cleared, not left to fire: an outstanding setTimeout keeps
  // node's event loop -- and so the whole test run -- alive until it does.
  var giveUp = null;
  var raced = await Promise.race([
    exited.then(function () { return "exited"; }),
    new Promise(function (resolve) {
      giveUp = setTimeout(function () { resolve("still running"); }, 60000);
    })
  ]);
  clearTimeout(giveUp);
  if (raced !== "exited") { await server.stop(); }
  assert.strictEqual(raced, "exited");
});

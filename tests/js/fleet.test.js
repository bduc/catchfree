"use strict";

/* Fleet filtering, sorting and the adaptive last-seen display.
 *
 * ~280 sites is why search carries the navigation at all (see app.js's own
 * module comment); these chips are the other half of that. Covers: what each
 * chip includes (and why disabled/unknown land where they do), chips
 * combining with the search box, the count reflecting both, a selection
 * dropped when a chip filters it away, sort by last seen with nulls last, the
 * last-seen column/sort option appearing and disappearing with the data, and
 * "held by someone else" only ever appearing when connectedUsers actually
 * says so.
 */

var assert = require("node:assert");
var test = require("node:test");

var harness = require("./harness.js");

function fleetApp(fleet, over) {
  var bridge = harness.makeBridge({
    snapshot: harness.snapshot(Object.assign({ fleet: fleet }, over || {}))
  });
  return harness.load({ bridge: bridge });
}

function names(app) {
  return app.all("#fleet-rows .row-name").map(function (n) { return n.textContent; });
}

function click(app, selector) {
  app.one(selector).click();
}

// -- what each chip matches, and why -----------------------------------

test("the Online chip matches exactly status online", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Aaa", status: "online" }),
    harness.device({ id: "2", name: "Bbb", status: "offline" }),
    harness.device({ id: "3", name: "Ccc", status: "waking" }),
    harness.device({ id: "4", name: "Ddd", status: "approval" }),
    harness.device({ id: "5", name: "Eee", status: "unknown" }),
    harness.device({ id: "6", name: "Fff", status: "disabled" })
  ];
  var app = await fleetApp(fleet);
  click(app, '.fleet-filters button[data-filter="online"]');
  await app.flush();
  assert.deepStrictEqual(names(app), ["Aaa"]);
  assert.strictEqual(app.one('.fleet-filters button[data-filter="online"]').getAttribute("aria-pressed"), "true");
  assert.strictEqual(app.one('.fleet-filters button[data-filter="all"]').getAttribute("aria-pressed"), "false");
});

test("the Offline chip means 'cannot be reached now' -- offline AND disabled, "
  + "the same rule the row's own Connect button already refuses on", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Aaa", status: "online" }),
    harness.device({ id: "2", name: "Bbb", status: "offline" }),
    harness.device({ id: "3", name: "Ccc", status: "disabled" }),
    harness.device({ id: "4", name: "Ddd", status: "waking" }),
    harness.device({ id: "5", name: "Eee", status: "approval" }),
    harness.device({ id: "6", name: "Fff", status: "unknown" })
  ];
  var app = await fleetApp(fleet);
  click(app, '.fleet-filters button[data-filter="offline"]');
  await app.flush();
  // waking/approval/unknown are mid-transition or simply unreported -- none
  // of them is the claim "cannot be reached now", so they stay out of this
  // chip. They are not lost: "All" (the default) still shows every one of
  // them, this is a narrower view, not the whole story.
  assert.deepStrictEqual(names(app), ["Bbb", "Ccc"]);
});

test("the Connected chip is the device we hold, union whatever connectedUsers reports",
  async function () {
    var fleet = [
      harness.device({ id: "1", name: "Aaa", status: "online" }),
      harness.device({ id: "2", name: "Bbb", status: "online", connectedUsers: [58204] }),
      harness.device({ id: "3", name: "Ccc", status: "online" })
    ];
    var app = await fleetApp(fleet, {
      state: "connected",
      status: { state: "connected", device: { id: "3", name: "Ccc" },
                gateway: "10.219.0.1", ifname: "tap0", vpnIp: "10.219.1.3",
                routes: ["192.168.3.0/24"], routeMode: "subnet", conflict: null, since: 1 }
    });
    click(app, '.fleet-filters button[data-filter="connected"]');
    await app.flush();
    // Bbb: someone else holds it (connectedUsers says so). Ccc: we hold it
    // (session state). Aaa has neither and is excluded.
    assert.deepStrictEqual(names(app).sort(), ["Bbb", "Ccc"]);
  });

test("no device is silently invisible: All always shows every status", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Aaa", status: "waking" }),
    harness.device({ id: "2", name: "Bbb", status: "approval" }),
    harness.device({ id: "3", name: "Ccc", status: "unknown" })
  ];
  var app = await fleetApp(fleet);
  assert.strictEqual(app.all("#fleet-rows .row").length, 3);
});

// -- chips combine with the search box, and the count reflects both -----

test("a chip and the search box combine rather than replace each other", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Boulangerie Lambert", status: "online" }),
    harness.device({ id: "2", name: "Boulangerie Dubois", status: "offline" }),
    harness.device({ id: "3", name: "Garage Deprez", status: "online" })
  ];
  var app = await fleetApp(fleet);
  click(app, '.fleet-filters button[data-filter="online"]');
  app.win.__setFilter("boulangerie");
  await app.flush();
  assert.deepStrictEqual(names(app), ["Boulangerie Lambert"]);
  assert.strictEqual(app.text("fleet-count"), "1 / 3");
});

test("the count reflects a chip alone, with no search text at all", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Aaa", status: "online" }),
    harness.device({ id: "2", name: "Bbb", status: "offline" })
  ];
  var app = await fleetApp(fleet);
  assert.strictEqual(app.text("fleet-count"), "2");
  click(app, '.fleet-filters button[data-filter="online"]');
  await app.flush();
  assert.strictEqual(app.text("fleet-count"), "1 / 2");
});

// -- keyboard/state hygiene ----------------------------------------------

test("a selection filtered away by a chip is dropped, the same as by search", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Aaa", status: "online" }),
    harness.device({ id: "2", name: "Bbb", status: "offline" })
  ];
  var app = await fleetApp(fleet);
  app.win.moveSelection(1);
  assert.strictEqual(app.win.ui.selected, "1");
  click(app, '.fleet-filters button[data-filter="offline"]');
  await app.flush();
  assert.strictEqual(app.win.ui.selected, null, "Aaa is gone from the offline view");
});

test("an expanded row survives a chip change, like it already does across search",
  async function () {
    var fleet = [
      harness.device({ id: "1", name: "Aaa", status: "online" }),
      harness.device({ id: "2", name: "Bbb", status: "offline" })
    ];
    var app = await fleetApp(fleet);
    app.one('#fleet-rows .row[data-id="1"]').click();
    await app.flush();
    assert.ok(app.one(".row-detail"), "Aaa starts expanded");
    click(app, '.fleet-filters button[data-filter="offline"]');
    await app.flush();
    assert.strictEqual(app.win.ui.expanded, "1", "still remembered while merely filtered out");
    click(app, '.fleet-filters button[data-filter="all"]');
    await app.flush();
    assert.ok(app.one(".row-detail"), "and its detail reappears once it is back in view");
  });

test("chips are plain, reachable buttons and announce aria-pressed", async function () {
  var app = await fleetApp([harness.device({ id: "1" })]);
  var buttons = app.all(".fleet-filters button[data-filter]");
  assert.strictEqual(buttons.length, 4);
  buttons.forEach(function (b) { assert.strictEqual(b.tagName, "BUTTON"); });
  assert.strictEqual(app.one('.fleet-filters button[data-filter="all"]').getAttribute("aria-pressed"), "true");
  click(app, '.fleet-filters button[data-filter="online"]');
  await app.flush();
  assert.strictEqual(app.one('.fleet-filters button[data-filter="online"]').getAttribute("aria-pressed"), "true");
  assert.strictEqual(app.one('.fleet-filters button[data-filter="all"]').getAttribute("aria-pressed"), "false");
});

// -- sort ------------------------------------------------------------------

test("sort by name is the default and unchanged", async function () {
  var fleet = [
    harness.device({ id: "1", name: "Ccc" }),
    harness.device({ id: "2", name: "Aaa" }),
    harness.device({ id: "3", name: "Bbb" })
  ];
  // fleet_rows() already sorts by name server-side; the fixture mirrors that.
  var app = await fleetApp([fleet[1], fleet[2], fleet[0]]);
  assert.deepStrictEqual(names(app), ["Aaa", "Bbb", "Ccc"]);
  assert.strictEqual(app.one('.fleet-sort button[data-sort="name"]').getAttribute("aria-pressed"), "true");
});

test("sort by last seen: most recent first, unknown last", async function () {
  var now = Date.UTC(2026, 8, 6, 12, 0, 0);
  var fleet = [
    harness.device({ id: "1", name: "Oldest", lastSeen: new Date(now - 6 * 86400000).toISOString() }),
    harness.device({ id: "2", name: "NoDate", lastSeen: null }),
    harness.device({ id: "3", name: "Newest", lastSeen: new Date(now - 45000).toISOString() }),
    harness.device({ id: "4", name: "Middle", lastSeen: new Date(now - 3600000).toISOString() })
  ];
  var app = await fleetApp(fleet);
  click(app, '.fleet-sort button[data-sort="lastSeen"]');
  await app.flush();
  assert.deepStrictEqual(names(app), ["Newest", "Middle", "Oldest", "NoDate"]);
});

test("the last-seen sort button is hidden, and cannot be selected, "
  + "while no row in the fleet has a lastSeen", async function () {
  var app = await fleetApp([
    harness.device({ id: "1", name: "Aaa", lastSeen: null }),
    harness.device({ id: "2", name: "Bbb", lastSeen: null })
  ]);
  var button = app.el("sort-last-seen");
  assert.strictEqual(button.hidden, true);
  assert.strictEqual(app.all("#fleet-rows .row-seen").length, 0,
    "and no last-seen column is drawn at all");
  // Clicked directly rather than through a real pointer, to prove the
  // handler itself refuses a hidden control and not merely that nothing can
  // reach it.
  button.click();
  await app.flush();
  assert.strictEqual(app.win.ui.fleetSort, "name");
});

test("the last-seen sort button and column appear the moment any row has one",
  async function () {
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa", lastSeen: null }),
      harness.device({ id: "2", name: "Bbb", lastSeen: new Date().toISOString() })
    ]);
    var button = app.el("sort-last-seen");
    assert.strictEqual(button.hidden, false);
    assert.strictEqual(app.all("#fleet-rows .row-seen").length, 2,
      "one per row -- a dash for the row that still has none");
  });

test("a row without its own lastSeen shows a dash once the column exists",
  async function () {
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa", lastSeen: null }),
      harness.device({ id: "2", name: "Bbb", lastSeen: new Date().toISOString() })
    ]);
    var cells = app.all("#fleet-rows .row-seen");
    var byRow = {};
    cells.forEach(function (c) { byRow[c.closest(".row").dataset.id] = c.textContent; });
    assert.strictEqual(byRow["1"], "—");
  });

test("switching to last-seen sort re-renders even though the row SET is unchanged",
  async function () {
    var now = Date.UTC(2026, 8, 6, 12, 0, 0);
    var fleet = [
      harness.device({ id: "1", name: "Aaa", lastSeen: new Date(now - 86400000).toISOString() }),
      harness.device({ id: "2", name: "Bbb", lastSeen: new Date(now - 45000).toISOString() })
    ];
    var app = await fleetApp(fleet);
    assert.deepStrictEqual(names(app), ["Aaa", "Bbb"], "name order to start with");
    click(app, '.fleet-sort button[data-sort="lastSeen"]');
    await app.flush();
    assert.deepStrictEqual(names(app), ["Bbb", "Aaa"], "the cache key learned about the sort");
  });

// -- held by someone else -------------------------------------------------

test("a row says 'in use' only when connectedUsers actually reports someone", async function () {
  var app = await fleetApp([
    harness.device({ id: "1", name: "Aaa", connectedUsers: [] }),
    harness.device({ id: "2", name: "Bbb", connectedUsers: [58204] })
  ]);
  assert.strictEqual(app.all("#fleet-rows .row-flag").length, 1);
  var flaggedRow = app.one("#fleet-rows .row-flag").closest(".row");
  assert.strictEqual(flaggedRow.dataset.id, "2");
  assert.match(flaggedRow.getAttribute("aria-label"), /in use by user 58204/);
});

test("the device WE hold is never described as held by someone else", async function () {
  var app = await fleetApp([
    harness.device({ id: "1", name: "Aaa", connectedUsers: [77] })
  ], {
    state: "connected",
    status: { state: "connected", device: { id: "1", name: "Aaa" },
              gateway: "10.219.0.1", ifname: "tap0", vpnIp: "10.219.1.1",
              routes: ["192.168.1.0/24"], routeMode: "subnet", conflict: null, since: 1 }
  });
  assert.strictEqual(app.all("#fleet-rows .row-flag").length, 0);
  assert.doesNotMatch(app.one("#fleet-rows .row").getAttribute("aria-label"), /in use/);
});

// -- and WHO is holding it ------------------------------------------------

/* Talk2M's holder shape is {id, name, isMe} (backend._holder), and each of
 * its three outcomes says something different to whoever is about to knock
 * that session off. Getting any of them wrong is worse than saying nothing:
 * naming the wrong person, or leaving a blank where a name should be, both
 * read as fact. */

test("a named holder is named, in the row and in its label", async function () {
  var app = await fleetApp([
    harness.device({ id: "1", name: "Aaa", description: "chaufferie",
                     connectedUsers: [{ id: 58204, name: "Jan Peeters", isMe: false }] })
  ]);
  var note = app.one("#fleet-rows .row-note");
  assert.strictEqual(note.textContent, "In useJan Peeters · chaufferie");
  assert.match(app.one("#fleet-rows .row").getAttribute("aria-label"), /in use by Jan Peeters/);
});

test("our own user, connected from somewhere else, is not 'another Talk2M user'",
  async function () {
    // The device is held by THIS account's user, but not by this window --
    // eCatcher on another machine, the CLI, a second browser. Connecting
    // still knocks that session off, so the row still flags it; calling it
    // someone else's would be a lie, and calling it free would be worse.
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa",
                       connectedUsers: [{ id: 77, name: "Ann De Keyser", isMe: true }] })
    ]);
    assert.strictEqual(app.all("#fleet-rows .row-flag").length, 1);
    assert.match(app.one("#fleet-rows .row-note").textContent, /your other session/);
    app.one('#fleet-rows .row[data-id="1"]').click();
    await app.flush();
    assert.match(app.one(".row-detail .card-note").textContent,
      /another session right now\. Connecting here will disconnect it\./);
  });

test("an unresolved holder keeps its id -- never a blank, never a guessed name",
  async function () {
    // User.getInfos is role-gated like most of this API, so a holder Talk2M
    // would not name arrives with name: null (backend._holder).
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa",
                       connectedUsers: [{ id: 93841, name: null, isMe: false }] })
    ]);
    assert.match(app.one("#fleet-rows .row-note").textContent, /user 93841/);
  });

test("more than one holder: ours wins the headline, the rest are a count",
  async function () {
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa", connectedUsers: [
        { id: 58204, name: "Jan Peeters", isMe: false },
        { id: 77, name: "Ann De Keyser", isMe: true }
      ] })
    ]);
    // Same rule as cli.py's format_holders(): "you already have this open
    // elsewhere" outranks naming whoever else also shows up connected.
    assert.match(app.one("#fleet-rows .row-note").textContent, /your other session \+1/);
    // ...and the expanded row lists every one of them, in the order Talk2M sent.
    app.one('#fleet-rows .row[data-id="1"]').click();
    await app.flush();
    var held = app.all(".row-detail .facts dt").filter(function (dt) {
      return dt.textContent === "Held by";
    })[0];
    assert.ok(held, "the detail names the field");
    var values = [];
    var sibling = held.parentNode.childNodes;
    sibling.forEach(function (n) { if (n.tagName === "DD") { values.push(n.textContent); } });
    assert.deepStrictEqual(values, ["Jan Peeters", "your other session"]);
  });

test("a holder can be searched for by name, like everything else on the row",
  async function () {
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa",
                       connectedUsers: [{ id: 58204, name: "Jan Peeters", isMe: false }] }),
      harness.device({ id: "2", name: "Bbb", connectedUsers: [] })
    ]);
    app.win.__setFilter("peeters");
    await app.flush();
    assert.deepStrictEqual(names(app), ["Aaa"]);
  });

test("a free device has no 'Held by' field at all, rather than a dash",
  async function () {
    var app = await fleetApp([harness.device({ id: "1", name: "Aaa", connectedUsers: [] })]);
    app.one('#fleet-rows .row[data-id="1"]').click();
    await app.flush();
    var labels = app.all(".row-detail .facts dt").map(function (dt) { return dt.textContent; });
    assert.strictEqual(labels.indexOf("Held by"), -1);
  });

test("the expanded detail warns before a knock-someone-off connect, never otherwise",
  async function () {
    var app = await fleetApp([
      harness.device({ id: "1", name: "Aaa", connectedUsers: [58204] }),
      harness.device({ id: "2", name: "Bbb", connectedUsers: [] })
    ]);
    app.one('#fleet-rows .row[data-id="1"]').click();
    await app.flush();
    assert.match(app.one(".row-detail .card-note").textContent, /disconnect them/);

    app.one('#fleet-rows .row[data-id="1"]').click();   // collapse
    app.one('#fleet-rows .row[data-id="2"]').click();   // expand the clean one
    await app.flush();
    assert.strictEqual(app.one(".row-detail .card-note"), null);
  });

// -- lastSeenText: the human wording, and its boundaries -------------------

test("lastSeenText: null and unparsable values say nothing at all", function () {
  var app;
  return fleetApp([]).then(function (a) {
    app = a;
    assert.strictEqual(app.win.lastSeenText(null), null);
    assert.strictEqual(app.win.lastSeenText(""), null);
    assert.strictEqual(app.win.lastSeenText("not a date"), null);
  });
});

test("lastSeenText: the relative ladder, boundary by boundary", async function () {
  var app = await fleetApp([]);
  var now = Date.UTC(2026, 8, 6, 12, 0, 0);
  function text(elapsedSeconds) {
    return app.win.lastSeenText(new Date(now - elapsedSeconds * 1000).toISOString(), now);
  }
  assert.strictEqual(text(0), "just now");
  assert.strictEqual(text(44), "just now");
  assert.strictEqual(text(45), "a minute ago");
  assert.strictEqual(text(89), "a minute ago");
  assert.strictEqual(text(90), "2 minutes ago");
  assert.strictEqual(text(120), "2 minutes ago");
  assert.strictEqual(text(3599), "60 minutes ago");
  assert.strictEqual(text(3600), "an hour ago");
  assert.strictEqual(text(5399), "an hour ago");
  assert.strictEqual(text(5400), "2 hours ago");
  assert.strictEqual(text(7200), "2 hours ago");
  assert.strictEqual(text(86399), "24 hours ago");
  assert.strictEqual(text(86400), "yesterday");
  assert.strictEqual(text(172799), "yesterday");
  assert.strictEqual(text(172800), "2 days ago");
  assert.strictEqual(text(604799), "7 days ago");
  assert.strictEqual(text(604800), "last week");
  assert.strictEqual(text(1209599), "last week");
  assert.strictEqual(text(1209600), "2 weeks ago");
  assert.strictEqual(text(4838399), "8 weeks ago");
  // 56 days: past the ladder, an absolute date -- same year as "now".
  assert.strictEqual(text(4838400), "12 Jul");
  // 60 days back, still 2026: day + short month.
  assert.strictEqual(text(60 * 86400), "8 Jul");
  // 400 days back lands in 2025: month + year, no day.
  assert.strictEqual(text(400 * 86400), "Aug 2025");
});

test("lastSeenText: a clock that stepped backwards reads as 'just now', never negative",
  async function () {
    var app = await fleetApp([]);
    var now = Date.UTC(2026, 8, 6, 12, 0, 0);
    assert.strictEqual(app.win.lastSeenText(new Date(now + 5000).toISOString(), now), "just now");
  });

test("lastSeenText: a naive (offset-less) timestamp is read as UTC, matching cli.py",
  async function () {
    // backend.py's own _last_seen() docstring: Talk2M's dateTime.iso8601 has no
    // offset, and cli.py's format_last_seen() treats that as UTC rather than
    // local time. A bare Date.parse() would read it as LOCAL time instead --
    // the same instant reported as two different ages between the CLI and
    // this GUI, which is exactly the bug this is testing against.
    var app = await fleetApp([]);
    var now = Date.UTC(2026, 8, 6, 12, 5, 0);   // 5 minutes after the naive value below
    assert.strictEqual(app.win.lastSeenText("2026-09-06T12:00:00", now), "5 minutes ago");
  });

test("lastSeenText: microsecond precision from Python's isoformat() still parses",
  async function () {
    var app = await fleetApp([]);
    var now = Date.UTC(2026, 8, 6, 12, 1, 0);
    assert.strictEqual(
      app.win.lastSeenText("2026-09-06T12:00:00.123456+00:00", now), "a minute ago");
  });

test("the row title carries the exact instant, unabridged", async function () {
  var iso = new Date().toISOString();
  var app = await fleetApp([harness.device({ id: "1", name: "Aaa", lastSeen: iso })]);
  assert.strictEqual(app.one("#fleet-rows .row-seen").title, iso);
});

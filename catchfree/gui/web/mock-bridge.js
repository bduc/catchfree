/* Browser-only stand-in for catchfree/gui/bridge.py.
 *
 * This is a TEST FIXTURE, not a second implementation. It exists so the web
 * layer can be built, reviewed and screenshotted at real scale -- 280 customer
 * sites -- with no account, no daemon, no root and no network. Every shape it
 * answers with is copied from bridge.py and backend.py; where the two ever
 * disagree, bridge.py is right and this file is the bug.
 *
 * IT IS OPT-IN, and that is structural rather than a check. index.html does
 * not reference this file; the only thing that fetches it is app.js's
 * loadFixture(), and only for a URL carrying ?mock=1 -- which a pywebview
 * window never has. So under the app this file is not merely inert, it is
 * never downloaded or evaluated at all.
 *
 * The guard below is the SECOND layer, not the first, and the ?mock=1 test in
 * it is the part that carries the weight. The other two clauses --
 * window.catchfree, window.pywebview -- cannot be trusted on their own:
 * pywebview publishes its api object ASYNCHRONOUSLY, so "neither is defined
 * yet" is not proof that we are in a plain browser. Relying on exactly that
 * is what once let this fixture install its 280 invented sites over a live
 * bridge, in a window whose buttons open VPN tunnels to real machinery.
 * ?mock=1 has no such timing: it is either in the URL when the page loads or
 * it never will be.
 */
(function () {
  "use strict";

  var search = (window.location && window.location.search) || "";
  if (!/(^|[?&])mock=1(&|$)/.test(search)) { return; }
  if (window.catchfree || window.pywebview) { return; }

  // -- the contract, copied from Python ---------------------------------

  // session.STEPS. Defined once, here: steps() serves it and the connect
  // simulation walks it, so there is no second list to drift from the first.
  var STEPS = ["endpoint", "tunnel", "registered", "device", "route"];

  // backend._FAKE_STEP_MESSAGES, near enough to read like the real thing.
  var STARTED = {
    endpoint: "Choosing a VPN endpoint",
    tunnel: "Bringing the tunnel up",
    registered: "Waiting for Talk2M to see the tunnel",
    device: "Connecting the device",
    route: "Routing the machine LAN"
  };

  // backend._FAKE_FAILURES, plus the fault each one would arrive as.
  var FAILURES = {
    endpoint: ["Error", "no UDP/TCP endpoint on vpn12; the 443/NAP fallback needs stunnel", ""],
    tunnel: ["Error", "openvpn exited during startup (rc=1)", ""],
    registered: ["ClientNotConnectedToVPN", "Talk2M does not see our VPN tunnel.",
                 "The tunnel came up locally but Talk2M has not registered it. " +
                 "Check that UDP 1194 outbound is not being dropped."],
    device: ["EwonOffline", "The Ewon is offline.",
             "It has to be powered on and connected to Talk2M before you can reach it."],
    route: ["Error", "route add failed: RTNETLINK answers: File exists", ""]
  };

  // What openvpn puts on stdout, which the session forwards as step "log".
  var OPENVPN_LINES = [
    "OpenVPN 2.6.9 x86_64-pc-linux-gnu [SSL (OpenSSL)] [LZO] [LZ4] [EPOLL]",
    "TCP/UDP: Preserving recently used remote address: [AF_INET]52.16.44.9:1194",
    "TUN/TAP device tap0 opened",
    "Initialization Sequence Completed"
  ];

  var GATEWAY = "10.219.12.30";
  var VPN_IP = "10.219.12.44";
  var IFNAME = "tap0";
  var ENDPOINT = "client.vpn12.talk2m.com:1194/udp";
  var LOG_LIMIT = 500;      // backend.LOG_LIMIT
  var BACKEND_KIND = "FakeBackend";   // this fixture stands in for FakeBackend

  // stats.STATS_KEYS -- every one of them can be null, always.
  var STATS_KEYS = ["ifname", "rxBytes", "txBytes", "rxPackets", "txPackets",
                    "rxDropped", "txDropped", "rxRate", "txRate", "rtt", "loss"];

  // bridge.SETTINGS_DEFAULTS, mirrored here only for this fixture's own
  // in-memory state -- there is no filesystem to persist to from a page
  // loaded over file://, so get_settings/set_settings below just hold this
  // in a variable for the life of the tab instead of writing
  // ~/.config/catchfree/config.json the way the real bridge does.
  var SETTINGS_DEFAULTS = {
    openvpnPath: "",
    protocol: "auto",
    apiHost: "",
    clientRevision: "",
    logVerbosity: "normal"
  };

  function idleStatus() {          // backend.idle_status()
    return {
      state: "idle", device: null, gateway: null, ifname: null, vpnIp: null,
      routes: [], routeMode: "none", conflict: null, since: null
    };
  }

  function idleStats() {           // stats.idle_stats()
    var out = {};
    for (var i = 0; i < STATS_KEYS.length; i++) { out[STATS_KEYS[i]] = null; }
    return out;
  }

  function fault(code, message, hint) {   // bridge._error()
    return { ok: false, error: { code: code, message: message, hint: hint || "" } };
  }

  // -- the fleet ---------------------------------------------------------

  /* Belgian, Hainaut, and shaped like the account this was written for: a
   * trade, a family name, a town, a duty. Names have to look real or the
   * table gets designed for labels that do not exist. */
  var TRADES = ["Atelier", "Boulangerie", "Brasserie", "Charpenterie", "Chocolaterie",
                "Fromagerie", "Garage", "Horticulture", "Imprimerie", "Laiterie",
                "Menuiserie", "Pepiniere", "Quincaillerie", "Serrurerie", "Tannerie"];
  var HOUSES = ["Lambert", "Dubois", "Deprez", "Vandamme", "Michiels", "Claes",
                "Wauters", "Renard", "Leroy", "Dupont", "Verhoeven", "Peeters",
                "Simon", "Maes"];
  var TOWNS = ["Marcq", "Verlin", "Ostiches", "Beloeil", "Ath", "Lessines",
               "Enghien", "Silly", "Chievres", "Frasnes", "Ellezelles"];
  var DUTIES = ["ligne de remplissage", "chaufferie", "station de pompage",
                "four", "atelier de coupe", "salle de traite", "compresseurs",
                "local technique", "quai de chargement"];

  function pad(number, width) {
    var text = String(number);
    while (text.length < width) { text = "0" + text; }
    return text;
  }

  /* backend.STATUS_NAMES -- online and offline dominate, the other three are
   * rare, which is exactly why the UI has to be built against them. */
  function statusFor(i) {
    if (i % 47 === 11) { return "waking"; }
    if (i % 61 === 13) { return "approval"; }
    if (i % 97 === 5) { return "disabled"; }
    if (i % 131 === 7) { return "unknown"; }
    return (i % 5 === 3 || i % 7 === 6) ? "offline" : "online";
  }

  function lanIpFor(i) {
    // Every 37th site sits on 192.168.1.0/24 -- the network a laptop is most
    // likely to already be on, so the route-conflict path has something real
    // to trigger on.
    if (i % 37 === 5) { return "192.168.1.1"; }
    if (i % 5 === 0) { return "10." + (20 + (i % 40)) + "." + (1 + (i % 200)) + ".1"; }
    return "192.168." + (2 + (i % 240)) + ".1";
  }

  function makeFleet(n) {
    var rows = [];
    var seen = {};
    for (var i = 0; i < n; i++) {
      var name = TRADES[i % TRADES.length] + " " + HOUSES[(i * 3) % HOUSES.length];
      if (seen[name]) { name += " " + TOWNS[i % TOWNS.length]; }
      if (seen[name]) { name += " " + (i + 1); }
      seen[name] = true;
      rows.push({
        id: 4000 + i,
        name: name,
        sn: String(16 + (i % 8)) + pad(1 + ((i * 7) % 52), 2) + "-" + pad(i + 11, 4),
        // "\u00b7" rather than a literal middle dot: loaded from file://,
        // a script inherits its encoding instead of declaring one.
        description: TOWNS[i % TOWNS.length] + " \u00b7 " + DUTIES[i % DUTIES.length],
        lanIp: lanIpFor(i),
        subnetMask: "255.255.255.0",
        vpnIp: null,
        status: statusFor(i)
      });
    }
    return rows.sort(function (a, b) { return a.name.localeCompare(b.name); });
  }

  // -- mutable state -----------------------------------------------------

  var state = {
    devices: makeFleet(280),
    loggedIn: false,
    account: null,
    user: null,
    serviceOk: true,
    status: idleStatus(),
    connectedId: null,
    events: [],
    statsBase: null,
    sampled: false,
    nextLogin: "ok",     // "ok" | "error" | "twoStep"
    settings: null       // set below, once `copy` exists
  };

  function now() { return Date.now() / 1000; }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function copy(value) { return JSON.parse(JSON.stringify(value)); }

  state.settings = copy(SETTINGS_DEFAULTS);

  /* Ask the page to re-read the snapshot. Used only where the real bridge
   * would have had nothing to push -- a login, a fleet swap, the service
   * going away. Anything that has a real Event goes through push(). */
  function refresh() {
    window.dispatchEvent(new Event("catchfree:refresh"));
  }

  function push(evt) {
    state.events.push(evt);
    if (state.events.length > LOG_LIMIT) { state.events.shift(); }
    if (typeof window.catchfreeEvent === "function") {
      window.catchfreeEvent(evt);
    }
  }

  function event(step, status, message, detail) {
    return { step: step, status: status, message: message, detail: detail || "" };
  }

  // backend.fleet_rows(): vpnIp is filled in for the connected device only.
  function fleetRows() {
    return state.devices.map(function (device) {
      var row = copy(device);
      row.vpnIp = (state.connectedId === device.id) ? GATEWAY : null;
      return row;
    });
  }

  function findDevice(id) {
    for (var i = 0; i < state.devices.length; i++) {
      if (String(state.devices[i].id) === String(id) || state.devices[i].name === id) {
        return state.devices[i];
      }
    }
    return null;
  }

  // backend.FakeBackend._route_fields()
  function routeFields(device) {
    var lan = device.lanIp.replace(/\.\d+$/, ".0") + "/24";
    if (device.lanIp.indexOf("192.168.1.") === 0) {
      return { routes: [device.lanIp + "/32"], routeMode: "hosts", conflict: lan };
    }
    return { routes: [lan], routeMode: "subnet", conflict: null };
  }

  function okMessage(step, device) {
    if (step === "endpoint") { return ENDPOINT; }
    if (step === "tunnel") { return IFNAME + " = " + VPN_IP; }
    if (step === "registered") { return "Talk2M sees the tunnel"; }
    if (step === "device") { return device.name + " is at " + GATEWAY; }
    var fields = routeFields(device);
    if (fields.routeMode === "hosts") {
      return fields.conflict + " overlaps a network you are already on; routed 1 host instead";
    }
    return fields.routes[0] + " via " + GATEWAY;
  }

  function advance(step, device) {
    if (step === "tunnel") {
      state.status.ifname = IFNAME;
      state.status.vpnIp = VPN_IP;
    } else if (step === "device") {
      state.status.gateway = GATEWAY;
    } else if (step === "route") {
      var fields = routeFields(device);
      state.status.routes = fields.routes;
      state.status.routeMode = fields.routeMode;
      state.status.conflict = fields.conflict;
    }
  }

  /* The connect sequence, as ConnectSession walks it: a start and an ok per
   * step, the tunnel step also forwarding openvpn's own stdout as step "log".
   *
   * opts.delay   -- milliseconds between steps (0 for an instant pose)
   * opts.failAt  -- emit a fail at this step and unwind, as the real one does
   * opts.pauseAt -- emit that step's "start" and stop there, leaving the UI
   *                 mid-connect for as long as the screenshot needs
   */
  function runConnect(deviceId, opts) {
    opts = opts || {};
    var delay = opts.delay === undefined ? 220 : opts.delay;
    var device = findDevice(deviceId);
    if (!state.loggedIn) { return Promise.resolve(fault("Error", "not logged in", "")); }
    if (!device) {
      return Promise.resolve(fault("Error", "no device " + deviceId + " in this account", ""));
    }
    if (state.status.state !== "idle") {
      return Promise.resolve(fault("SessionBusy",
        "already connected to " + (state.status.device || {}).name,
        "disconnect it first"));
    }

    state.status = idleStatus();
    state.status.state = "connecting";
    state.status.device = copy(device);
    state.statsBase = null;
    state.sampled = false;
    refresh();

    var index = 0;
    function nextStep() {
      if (index >= STEPS.length) {
        state.connectedId = device.id;
        state.status.state = "connected";
        state.status.since = now();
        refresh();
        return { ok: true, result: copy(state.status) };
      }
      var step = STEPS[index++];
      push(event(step, "start", STARTED[step]));
      if (step === "tunnel") {
        for (var i = 0; i < OPENVPN_LINES.length; i++) {
          push(event("log", "ok", OPENVPN_LINES[i]));
        }
      }
      if (opts.pauseAt === step) {
        return { ok: true, result: copy(state.status) };   // deliberately unfinished
      }
      return sleep(delay).then(function () {
        if (opts.failAt === step) {
          var refusal = FAILURES[step];
          push(event(step, "fail", refusal[1], refusal[2]));
          state.status = idleStatus();
          state.connectedId = null;
          refresh();
          return fault(refusal[0], refusal[1], refusal[2]);
        }
        advance(step, device);
        push(event(step, "ok", okMessage(step, device)));
        return sleep(delay).then(nextStep);
      });
    }
    return Promise.resolve().then(nextStep);
  }

  // stats.Sampler: no baseline, no rate. The first sample after a connect has
  // totals and null rates, and the UI has to survive that.
  function sample() {
    if (state.status.state !== "connected") {
      state.statsBase = null;
      state.sampled = false;
      return idleStats();
    }
    if (state.statsBase === null) { state.statsBase = now(); }
    var elapsed = Math.max(0, now() - state.statsBase);

    /* A real remote-maintenance link is not a flat line: an engineer's session
     * is mostly idle, punctuated by bursts when a file transfers or an HMI page
     * loads. A constant rate here would make the sparklines render as a
     * straight line, which looks identical to a broken sparkline -- so the
     * fixture has to have shape or it cannot be reviewed. Deterministic, not
     * random, so two screenshots of the same moment match. */
    var burst = Math.max(0, Math.sin(elapsed / 6) + Math.sin(elapsed / 2.3) * 0.6);
    var rxRate = 900 + burst * 11000;
    var txRate = 300 + burst * 2200;
    var rx = Math.floor(4096 + elapsed * 900 + burst * 9000);
    var tx = Math.floor(1024 + elapsed * 300 + burst * 1800);
    var haveBaseline = state.sampled;
    state.sampled = true;
    return {
      ifname: state.status.ifname,
      rxBytes: rx,
      txBytes: tx,
      rxPackets: Math.floor(rx / 512),
      txPackets: Math.floor(tx / 256),
      rxDropped: 0,
      txDropped: 0,
      // Only the RATES lack a baseline on the first sample -- they are a
      // difference between two counter reads, and there has only been one.
      // rtt/loss come from a ping, which needs no baseline: both the real
      // DirectBackend and FakeBackend answer them on the very first call.
      // Nulling them here would make the UI build a loading state that the
      // real bridge never produces.
      rxRate: haveBaseline ? Math.round(rxRate) : null,
      txRate: haveBaseline ? Math.round(txRate) : null,
      // Latency wanders the way a 4G-backed site's does, and crosses the
      // 150ms threshold occasionally so the colouring is exercised.
      rtt: 38.5 + burst * 130 + Math.sin(elapsed / 3.7) * 12,
      loss: 0
    };
  }

  // -- the bridge --------------------------------------------------------

  window.catchfree = {
    // bridge.Bridge.snapshot(): the same nine keys in every state.
    snapshot: function () {
      return Promise.resolve({
        state: state.serviceOk ? state.status.state : "idle",
        status: state.serviceOk ? copy(state.status) : null,
        stats: state.serviceOk ? sample() : idleStats(),
        fleet: state.loggedIn ? fleetRows() : [],
        account: state.account,
        user: state.user,
        deviceCount: state.loggedIn ? state.devices.length : 0,
        serviceOk: state.serviceOk,
        backendKind: BACKEND_KIND
      });
    },

    // bridge.Bridge.steps(): the list itself, no envelope -- it cannot fail.
    steps: function () {
      return Promise.resolve(STEPS.slice());
    },

    status: function () {
      if (!state.serviceOk) {
        return Promise.resolve(fault("ServiceUnavailable",
          "the catchfree service is not running",
          "start it with systemctl start catchfreed"));
      }
      return Promise.resolve({ ok: true, result: copy(state.status) });
    },

    stats: function () {
      return Promise.resolve({ ok: true, result: sample() });
    },

    fleet: function () {
      if (!state.loggedIn) { return Promise.resolve(fault("Error", "not logged in", "")); }
      return Promise.resolve({ ok: true, rows: fleetRows() });
    },

    logs: function (limit) {
      var count = limit === undefined ? 200 : limit;
      return Promise.resolve({ ok: true, rows: copy(state.events.slice(-count)) });
    },

    login: function (account, user, password, smsCode, sendSms) {
      if (state.nextLogin === "error") {
        return Promise.resolve(fault("InvalidCredentials",
          "Incorrect account, user or password.",
          "All three have to match -- check the account name as well as the username."));
      }
      if (state.nextLogin === "twoStep" && !smsCode) {
        // bridge.login()'s two-step branch: ok false, twoStep set, error null.
        // sendSms is accepted and ignored: asking for a code and being told
        // one is needed are the same answer from here.
        return Promise.resolve({
          ok: false,
          twoStep: {
            primaryPhoneNumberTail: "42",
            remainingAttemptCount: 3,
            isWrongTwoStepAuthenticationCode: false
          },
          error: null
        });
      }
      state.loggedIn = true;
      state.account = account || "demo-account";
      state.user = user || "demo-user";
      refresh();
      return Promise.resolve({
        ok: true, rows: fleetRows(), userId: 77,
        account: state.account, user: state.user
      });
    },

    connect: function (deviceId) { return runConnect(deviceId, {}); },

    disconnect: function () {
      state.connectedId = null;
      state.status = idleStatus();
      state.statsBase = null;
      state.sampled = false;
      refresh();
      return Promise.resolve({ ok: true });
    },

    // bridge.Bridge.get_settings()/set_settings(): the same shapes, held in
    // memory for the life of the tab rather than written to
    // ~/.config/catchfree/config.json (there is no filesystem to write to
    // from file://). set_settings mirrors the real bridge's own rule: only
    // SETTINGS_DEFAULTS' own keys are ever looked at, so this fixture cannot
    // be driven into persisting a "password" either.
    get_settings: function () {
      return Promise.resolve({ ok: true, settings: copy(state.settings) });
    },

    set_settings: function (patch) {
      if (patch && typeof patch === "object") {
        Object.keys(SETTINGS_DEFAULTS).forEach(function (key) {
          if (typeof patch[key] === "string") { state.settings[key] = patch[key]; }
        });
      }
      return Promise.resolve({ ok: true, settings: copy(state.settings) });
    }
  };

  // -- the screenshot driver's hooks -------------------------------------

  /* Browser only. tools/screenshot.py poses the UI through these; nothing in
   * app.js may call them. login-error and login-2fa fill the form fields and
   * submit them (submitLoginForm(), above) exactly as a person typing would,
   * so those two poses exercise app.js's real attemptLogin() and this file's
   * own login() rather than writing #login-error/#two-step directly.
   */

  var STATE_NAMES = ["login", "login-error", "login-2fa", "idle", "connecting",
                     "connected", "conflict", "failed", "search", "logs",
                     "settings", "blocked"];

  function signIn() {
    state.loggedIn = true;
    state.account = state.account || "demo-account";
    state.user = state.user || "demo-user";
  }

  function reset() {
    state.loggedIn = false;
    state.account = null;
    state.user = null;
    state.serviceOk = true;
    state.status = idleStatus();
    state.connectedId = null;
    state.events = [];
    state.statsBase = null;
    state.sampled = false;
    state.nextLogin = "ok";
    state.smsSent = false;
    state.settings = copy(SETTINGS_DEFAULTS);
    var error = document.getElementById("login-error");
    var twoStep = document.getElementById("two-step");
    if (error) { error.hidden = true; error.textContent = ""; }
    if (twoStep) { twoStep.hidden = true; }
    var search = document.getElementById("search");
    if (search) { search.value = ""; }
  }

  function fill(name, text) {
    var input = document.querySelector('#login-form [name="' + name + '"]');
    if (input) { input.value = text; }
  }

  /* Drives the real login form exactly as a person would: fill the fields,
   * then dispatch the same "submit" event app.js listens for, so login-error
   * and login-2fa exercise app.js's own attemptLogin() -- and this file's own
   * login() below -- instead of posing #login-error/#two-step directly.
   * sleep(0) is a real setTimeout, so it runs after the microtask chain
   * attemptLogin kicks off (window.catchfree.login().then().catch()) has had
   * a turn to finish and paint its result, before the caller (setState's own
   * promise, which tools/screenshot.py awaits) looks at the DOM. */
  function submitLoginForm() {
    var form = document.getElementById("login-form");
    if (!form) { return Promise.resolve(); }
    var submitted;
    try {
      submitted = new Event("submit", { bubbles: true, cancelable: true });
    } catch (e) {
      submitted = document.createEvent("Event");
      submitted.initEvent("submit", true, true);
    }
    form.dispatchEvent(submitted);
    return sleep(0);
  }

  // The first site on a colliding LAN, for the route-conflict pose.
  function conflictDevice() {
    for (var i = 0; i < state.devices.length; i++) {
      if (state.devices[i].lanIp.indexOf("192.168.1.") === 0) { return state.devices[i]; }
    }
    return state.devices[0];
  }

  function reachableDevice() {
    for (var i = 0; i < state.devices.length; i++) {
      if (state.devices[i].status === "online"
          && state.devices[i].lanIp.indexOf("192.168.1.") !== 0) {
        return state.devices[i];
      }
    }
    return state.devices[0];
  }

  function setState(name) {
    reset();
    switch (name) {
    case "login":
      break;
    case "login-error":
      state.nextLogin = "error";
      fill("account", "demo-account");
      fill("user", "demo-user");
      fill("password", "wrong-password");
      return submitLoginForm();
    case "login-2fa":
      state.nextLogin = "twoStep";
      fill("account", "demo-account");
      fill("user", "demo-user");
      fill("password", "correct-password");
      return submitLoginForm();
    case "idle":
      signIn();
      break;
    case "connecting":
      signIn();
      // Pauses at the third step and stays there: a mid-connect pose the
      // screenshot can take at its leisure.
      return runConnect(reachableDevice().id, { delay: 40, pauseAt: "registered" });
    case "connected":
      signIn();
      return runConnect(reachableDevice().id, { delay: 0 });
    case "conflict":
      signIn();
      return runConnect(conflictDevice().id, { delay: 0 });
    case "failed":
      signIn();
      return runConnect(reachableDevice().id, { delay: 0, failAt: "device" });
    case "search":
      signIn();
      refresh();
      // One tick, so the page has rendered the fleet the filter applies to.
      return Promise.resolve().then(function () {
        var search = document.getElementById("search");
        if (search) {
          search.value = "boulangerie";
          search.dispatchEvent(new Event("input", { bubbles: true }));
        }
      });
    case "logs":
      signIn();
      return runConnect(reachableDevice().id, { delay: 0 }).then(function () {
        var logs = document.getElementById("logs");
        if (logs) { logs.open = true; }
      });
    case "settings":
      signIn();
      refresh();
      // Drives the real #open-settings button rather than calling
      // showModal() directly, exactly like login-error/login-2fa drive the
      // real login form above: this exercises app.js's own openSettings()
      // (and this file's own get_settings()) instead of posing the dialog
      // open with nothing behind it.
      return Promise.resolve().then(function () {
        var button = document.getElementById("open-settings");
        if (button) { button.click(); }
      });
    case "blocked":
      signIn();
      state.serviceOk = false;
      break;
    default:
      return Promise.reject(new Error("unknown mock state: " + name));
    }
    refresh();
    return Promise.resolve();
  }

  window.__mock = {
    states: STATE_NAMES.slice(),
    setState: setState,
    setFleet: function (n) {
      state.devices = makeFleet(n);
      state.connectedId = null;
      state.status = idleStatus();
      refresh();
      return Promise.resolve(n);
    },
    emit: function (evt) {
      push(evt);
      return Promise.resolve();
    },
    reset: function () {
      reset();
      refresh();
      return Promise.resolve();
    }
  };
})();

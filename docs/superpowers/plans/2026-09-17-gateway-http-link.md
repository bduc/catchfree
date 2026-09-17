# Gateway HTTP Link Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the connection card's **Gateway** row — the Ewon's address on the VPN — a link that opens the device's own web page, in both the Qt fleet window and the browser UI.

**Architecture:** The decision ("is there a page to open, and at what URL") lives in the two stdlib-only presentation layers, `catchfree/desktop/fleet.py` and `catchfree/web/assets/app.js`, which already hold every other rule about what the card says. Qt renders the anchor and emits an intent; `tray.py` — which already owns an injected browser opener — is the only thing that opens anything. The browser UI renders a real `<a>`.

**Tech Stack:** Python 3.9+ stdlib (`ipaddress`, `html`), PyQt6 (`catchfree/desktop/` only), plain ES5-style JavaScript with no build step, `node --test` for the JS suite.

**Spec:** `docs/superpowers/specs/2026-09-17-gateway-http-link-design.md`

## Global Constraints

- Python 3.9+. **Standard library only** everywhere except `catchfree/desktop/`. `fleet.py` must keep importing no PyQt6 at all — `tests/test_desktop.py` scans for this.
- `%`-formatting, not f-strings, matching what is there.
- No npm, no build step, no new dependency. `app.js` stays ES5-flavoured (`var`, `function`).
- **Never `innerHTML`** in `app.js` — `tests/js/markup.test.js` enforces this.
- Every Qt test runs under `QT_QPA_PLATFORM=offscreen` and skips whole when PyQt6 is absent (trap 11). **Never run anything Qt without it.**
- `openExternalLinks` must stay **False** on every label. A test that activates the link must not launch a browser.
- The label stays exactly `"Gateway"`. Nothing is renamed.
- The anchor text and `href` are only ever built from a string that has already been validated as a bare IPv4 literal.
- Commit after each task. Run the full suite before each commit: `python3 -m unittest discover -s tests -t . -v` and `node --test tests/js/*.test.js`.

---

### Task 1: The URL decision, in the Qt-free layer

`fleet.py` learns to answer "what does the Gateway row link to". No Qt, no widgets — this is the whole rule, and it is tested with no display.

**Files:**
- Modify: `catchfree/desktop/fleet.py` (add `import ipaddress` at the top of the import block; add `GATEWAY_LABEL`, `gateway_url`, `connection_links` next to `connection_rows` at line 580)
- Test: `tests/test_desktop_fleet.py`

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `fleet.GATEWAY_LABEL` — the str `"Gateway"`.
  - `fleet.gateway_url(status) -> str | None` — `"http://10.219.12.30"` or `None`.
  - `fleet.connection_links(status) -> dict` — `{"Gateway": url}` or `{}`. This is what Task 2 passes to `_Facts.set_pairs`.
  - `fleet.connection_rows(status)` keeps its current signature and output, unchanged.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_desktop_fleet.py`, after the existing `test_an_empty_status_is_all_dashes_rather_than_a_crash` (line 398) and before `class FakeDataMarkTests`:

```python
class GatewayUrlTests(unittest.TestCase):
    """What the Gateway row links to, and -- mostly -- when it does not.

    The answer is handed to a browser, and in the Qt window to the rich-text
    engine, so "no link" is the correct outcome for everything that is not
    unmistakably an address. Port 80 is implicit, which is eCatcher's own
    default (ActiveConnectionTreeModel.rootHttpPort = 80).
    """

    def test_a_connected_gateway_becomes_an_http_url(self):
        self.assertEqual(fleet.gateway_url({"gateway": "10.219.12.30"}),
                         "http://10.219.12.30")

    def test_nothing_connected_means_nothing_to_open(self):
        self.assertIsNone(fleet.gateway_url({}))
        self.assertIsNone(fleet.gateway_url(None))
        self.assertIsNone(fleet.gateway_url({"gateway": None}))

    def test_only_a_bare_ipv4_literal_ever_becomes_a_link(self):
        for value in ("ewon.example.com", "fd00::1", "javascript:alert(1)",
                      "10.0.0.1 ; rm -rf /", "10.0.0.1/24", "http://10.0.0.1",
                      "10.0.0.256", "010.0.0.1", " 10.0.0.1", "", 10, True):
            self.assertIsNone(fleet.gateway_url({"gateway": value}),
                              "%r must not become a link" % (value,))

    def test_the_link_map_names_the_row_it_belongs_to(self):
        self.assertEqual(fleet.connection_links({"gateway": "10.219.12.30"}),
                         {"Gateway": "http://10.219.12.30"})
        # And the label really is the one connection_rows() produces, so the
        # two cannot drift apart into a link nothing renders.
        rows = dict(fleet.connection_rows({"gateway": "10.219.12.30"}))
        self.assertIn(fleet.GATEWAY_LABEL, rows)

    def test_a_session_with_no_link_gets_an_empty_map_not_a_none(self):
        # set_pairs()' caller does `links or {}`, but an empty dict here is
        # the honest answer and keeps that a belt rather than the braces.
        self.assertEqual(fleet.connection_links({}), {})
        self.assertEqual(fleet.connection_links({"gateway": "nope"}), {})
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_desktop_fleet.GatewayUrlTests -v`

Expected: FAIL — `AttributeError: module 'catchfree.desktop.fleet' has no attribute 'gateway_url'`

- [ ] **Step 3: Add the import**

In `catchfree/desktop/fleet.py`, the import block at line 38 currently reads:

```python
from ..display import (DASH, format_bytes, format_lan, format_last_seen,
                       format_rate, headline_holder, holders_of, security_flag)
from ..session import State
```

Put a stdlib import above it, separated by a blank line:

```python
import ipaddress

from ..display import (DASH, format_bytes, format_lan, format_last_seen,
                       format_rate, headline_holder, holders_of, security_flag)
from ..session import State
```

- [ ] **Step 4: Write the implementation**

In `catchfree/desktop/fleet.py`, immediately **above** `def connection_rows(status):` (currently line 580), add:

```python
# The Gateway row's label, named once because two things need to agree on it:
# connection_rows() below, which produces the row, and connection_links(),
# which says that row is a link. A string literal in both is a drift waiting
# to happen -- a link keyed to a label nothing renders is silent.
GATEWAY_LABEL = "Gateway"


def gateway_url(status):
    """`http://<the Ewon's VPN address>`, or None when there is nothing to open.

    An Ewon serves its own web interface on the address Talk2M hands back from
    connectDevice -- `status["gateway"]`, the very value the Gateway row shows.
    Port 80 is implicit, which is eCatcher's own default: see
    `ActiveConnectionTreeModel.rootHttpPort = 80`, which only reads the device's
    real HTTP port when firewall filtering is level 3 or higher. Reading that
    would cost an API call this client deliberately does not make, and the
    consequence -- a link to a port nothing answers on -- is a browser error
    page, never a wrong action.

    None for everything that is not a bare IPv4 literal: an idle session, a
    missing field, a hostname, an IPv6 address, `javascript:...`, anything with
    a space in it, anything that is not a string at all. That is not
    defensiveness for its own sake. This answer is handed to a browser, and in
    the Qt window it is also the one string in that card allowed near the
    rich-text engine (see window.py's `_Facts`). "No link" is a correct,
    complete outcome for every one of those inputs, so it is the default.

    The same rule exists a second time, in `web/assets/app.js`'s `gatewayUrl`,
    for the browser front end -- which cannot import this. The two are kept
    honest by testing the same cases on both sides, including the leading-zero
    one that `ipaddress` rejects and a naive regex would not.
    """
    gateway = (status or {}).get("gateway")
    # bool is an int, and neither is an address. isinstance first, so a
    # non-string never reaches IPv4Address at all.
    if not isinstance(gateway, str):
        return None
    try:
        ipaddress.IPv4Address(gateway)
    except ValueError:
        # AddressValueError, which is a ValueError. Surrounding whitespace,
        # a leading zero, a prefix length and five octets all land here.
        return None
    return "http://%s" % gateway


def connection_links(status):
    """Which of connection_rows()' labels are links, and to what.

    A dict rather than a fourth element on each row: the rows are (label,
    value) pairs that three call sites and a pile of tests already read that
    way, and all but one row will never be a link. Empty for most sessions,
    which is the shape `_Facts.set_pairs` expects.
    """
    url = gateway_url(status)
    return {GATEWAY_LABEL: url} if url else {}
```

Then change the first line of `connection_rows`' row list to use the constant. It currently reads:

```python
    rows = [("Gateway", status.get("gateway") or DASH),
```

Make it:

```python
    rows = [(GATEWAY_LABEL, status.get("gateway") or DASH),
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_desktop_fleet -v`

Expected: PASS, all of it — the pre-existing `connection_rows` cases included, since its output is unchanged.

- [ ] **Step 6: Prove fleet.py is still Qt-free**

Run: `python3 -m unittest tests.test_desktop -v`

Expected: PASS. This is the import scan that keeps `catchfree/` free of PyQt6 outside `desktop/`, plus the subprocess that blocks `PyQt6` and runs the CLI.

- [ ] **Step 7: Commit**

```bash
git add catchfree/desktop/fleet.py tests/test_desktop_fleet.py
git commit -m "Work out what the Gateway row would open, with no toolkit in the room"
```

---

### Task 2: The Qt anchor, and the intent it emits

`_Facts` learns to render one row as a link; the window emits the URL and opens nothing itself.

**Files:**
- Modify: `catchfree/desktop/window.py` (add `import html` above the PyQt6 imports; `_Facts` at lines 178-216; the signal block at lines 507-520; the `set_pairs` call at line 994)
- Test: `tests/test_desktop_window.py`

**Interfaces:**
- Consumes: `fleet.connection_rows(status)`, `fleet.connection_links(status)`, `fleet.GATEWAY_LABEL` from Task 1.
- Produces:
  - `_Facts.set_pairs(pairs, links=None)` — `links` maps a label to a URL. Default `None` keeps the stats readout's call (line 995) working untouched.
  - `_Facts.link_activated = pyqtSignal(object)` — the URL a click asked for.
  - `FleetWindow.device_page_requested = pyqtSignal(object)` — the same URL, as an intent. Task 3 connects to this.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_desktop_window.py`, inside the same test case class that holds `test_disconnect_puts_it_back` (around line 698 — it has `self.build()`, `self.tray`, `self.backend`, `self.settle()` available):

```python
    def test_the_gateway_row_opens_the_ewons_own_page(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.backend.connect("MACHINE-042")
        self.tray.request_snapshot()
        self.settle(rounds=3)

        _caption, value = self.window._facts._rows[fleet_module.GATEWAY_LABEL]
        # The address is still the text of the row, unchanged -- a link here
        # must not cost anyone the ability to read or copy the address.
        self.assertEqual(value.text(),
                         '<a href="http://10.219.12.30">10.219.12.30</a>')
        self.assertEqual(value.textFormat(), Qt.TextFormat.RichText)
        # Still selectable, so "paste it into a VNC client" still works, and
        # now reachable by mouse as a link.
        flags = value.textInteractionFlags()
        self.assertTrue(flags & Qt.TextInteractionFlag.TextSelectableByMouse)
        self.assertTrue(flags & Qt.TextInteractionFlag.LinksAccessibleByMouse)

        # THE IMPORTANT ONE. Qt must not be the thing that launches a browser:
        # this assertion is what stops this very test from opening one on the
        # desktop of whoever runs the suite.
        self.assertFalse(value.openExternalLinks())

        asked = []
        self.window.device_page_requested.connect(asked.append)
        value.linkActivated.emit("http://10.219.12.30")
        APP.processEvents()
        self.assertEqual(asked, ["http://10.219.12.30"])

    def test_an_idle_card_has_no_link_left_behind(self):
        self.build()
        self.tray.request_snapshot()
        self.settle()
        self.backend.connect("MACHINE-042")
        self.tray.request_snapshot()
        self.settle(rounds=3)
        self.backend.disconnect()
        self.tray.request_snapshot()
        self.settle(rounds=3)

        _caption, value = self.window._facts._rows[fleet_module.GATEWAY_LABEL]
        # The row reverts all the way to plain text: a stale anchor pointing at
        # the site you just left is worse than no anchor, and PlainText is what
        # keeps every other value in this card from being read as markup.
        self.assertEqual(value.textFormat(), Qt.TextFormat.PlainText)
        self.assertNotIn("<a", value.text())

    def test_a_gateway_that_is_not_an_address_stays_characters(self):
        # The rich-text engine never sees anything gateway_url() did not
        # vouch for. Driven through set_pairs directly: no backend produces
        # this, and that is exactly why it is worth pinning.
        self.build()
        hostile = {"gateway": "<b>10.0.0.1</b>", "ifname": "tap0",
                   "vpnIp": "10.0.0.9", "routes": [], "conflict": None}
        self.window._facts.set_pairs(fleet_module.connection_rows(hostile),
                                     fleet_module.connection_links(hostile))
        _caption, value = self.window._facts._rows[fleet_module.GATEWAY_LABEL]
        self.assertEqual(value.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(value.text(), "<b>10.0.0.1</b>")
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `QT_QPA_PLATFORM=offscreen python3 -m unittest tests.test_desktop_window -v -k gateway`

Expected: FAIL — `AttributeError: 'FleetWindow' object has no attribute 'device_page_requested'`, and a `TypeError` about `set_pairs` taking 2 positional arguments.

- [ ] **Step 3: Add the stdlib import**

In `catchfree/desktop/window.py`, line 69 currently begins the imports with PyQt6. Put the stdlib import above it:

```python
import html

from PyQt6.QtCore import QPointF, QSize, Qt, QTimer, pyqtSignal
```

- [ ] **Step 4: Teach `_Facts` about links**

Replace the whole of `class _Facts` (lines 178-216) with:

```python
class _Facts(QWidget):
    """A QFormLayout whose rows appear and disappear without being rebuilt.

    Both readouts in the connection card are (label, value) pairs where the set
    of labels varies -- `Overlaps` and `Route mode` only exist when there is a
    route conflict. Rebuilding the layout each time would churn widgets once a
    second and make the card flicker; hiding rows does not.

    Rows are created on first sight of a label and then only ever hidden, so
    this needs no list of labels declared up front and cannot fall out of step
    with the functions in fleet.py that produce the pairs.

    THE ONE PLACE IN THIS WINDOW THAT RENDERS MARKUP, and it is worth saying
    why that is safe here and nowhere else. `_plain` exists because almost
    every label in this window carries text this process did not write -- a
    device name, a site description, whatever openvpn said -- and Qt's AutoText
    would render a site called "<b>Acme</b>" in bold. A link needs the
    rich-text engine, so exactly one row gets it, under three conditions:

      * `links` only ever names a label whose value `fleet.gateway_url` has
        already accepted as a bare IPv4 literal (see `fleet.connection_links`);
      * both halves of the anchor still go through `html.escape`, so a future
        caller that skips that validation gets an unclickable, correctly
        displayed string rather than a hole;
      * a row with no link is set back to PlainText, every time, so
        disconnecting cannot leave an anchor pointing at the site you left.

    The click leaves as a signal. `setOpenExternalLinks(True)` would be one
    line and would have Qt launch the browser straight from the widget -- which
    this window has no business doing (it holds no session and emits intents),
    and which a test driving the window could not intercept: it would open a
    real browser on the desktop of whoever ran the suite.
    """

    # The URL a click asked for. `object` rather than a typed signal, matching
    # every other intent in this file.
    link_activated = pyqtSignal(object)

    def __init__(self, parent=None):
        QWidget.__init__(self, parent)
        self._form = QFormLayout(self)
        self._form.setContentsMargins(0, 0, 0, 0)
        self._form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        self._rows = {}

    def set_pairs(self, pairs, links=None):
        links = links or {}
        wanted = {}
        for label, value in pairs:
            wanted[label] = value
            if label not in self._rows:
                caption = _dim(QLabel(label))
                value_label = QLabel("")
                value_label.setTextInteractionFlags(
                    Qt.TextInteractionFlag.TextSelectableByMouse
                    | Qt.TextInteractionFlag.LinksAccessibleByMouse)
                # Never True. See the class docstring.
                value_label.setOpenExternalLinks(False)
                value_label.linkActivated.connect(self.link_activated.emit)
                self._form.addRow(caption, value_label)
                self._rows[label] = (caption, value_label)
            caption, value_label = self._rows[label]
            url = links.get(label)
            if url:
                value_label.setTextFormat(Qt.TextFormat.RichText)
                value_label.setText('<a href="%s">%s</a>'
                                    % (html.escape(url, quote=True),
                                       html.escape(value)))
            else:
                _plain(value_label)
                value_label.setText(value)
            caption.setVisible(True)
            value_label.setVisible(True)
        for label, (caption, value_label) in self._rows.items():
            if label not in wanted:
                caption.setVisible(False)
                value_label.setVisible(False)
```

- [ ] **Step 5: Add the window's signal**

In `catchfree/desktop/window.py`, in the signal block, after `browser_requested` (line 516), add:

```python
    # The connected Ewon's own web page, asked for by clicking the Gateway
    # row. Distinct from browser_requested just above, which opens THIS
    # client's web UI: this one opens the device's. `object` for the same
    # reason as the rest -- it is a plain str and a typed signal would coerce
    # it. The tray does the opening; this window never does.
    device_page_requested = pyqtSignal(object)
```

- [ ] **Step 6: Forward the facts' signal, and pass the links**

Find `self._facts` where it is constructed in `_build_card` (search for `_Facts(`) and add one line immediately after the construction:

```python
        self._facts.link_activated.connect(self.device_page_requested)
```

Then at line 994, replace:

```python
            self._facts.set_pairs(fleet_module.connection_rows(status))
```

with:

```python
            self._facts.set_pairs(fleet_module.connection_rows(status),
                                  fleet_module.connection_links(status))
```

Leave line 995 (`self._stats.set_pairs(...)`) exactly as it is: the stats readout has no links and the default argument covers it.

**Do not set a colour on the anchor.** Qt paints it in the palette's `Link` role by default, which follows the session's colour scheme for free. A hex value would be wrong on one of the two schemes — the same reason `_dim` reaches for `placeholderText()` instead of a literal.

- [ ] **Step 7: Run the tests to verify they pass**

Run: `QT_QPA_PLATFORM=offscreen python3 -m unittest tests.test_desktop_window -v`

Expected: PASS, the whole file — including the pre-existing case that asserts a log line containing `<script>` comes out as characters.

- [ ] **Step 8: Commit**

```bash
git add catchfree/desktop/window.py tests/test_desktop_window.py
git commit -m "Let the Gateway row be clicked, without letting Qt open anything"
```

---

### Task 3: The tray opens it

The intent reaches the one object that already knows how to open a browser.

**Files:**
- Modify: `catchfree/desktop/tray.py` (the window-wiring block at lines 371-382)
- Test: `tests/test_desktop_tray.py`

**Interfaces:**
- Consumes: `FleetWindow.device_page_requested` from Task 2; `self._opener`, already `opener or webbrowser.open` at line 261; `_guard(where, call, *args)` at line 118.
- Produces: nothing new.

- [ ] **Step 1: Write the failing test**

Add to `tests/test_desktop_tray.py`, in the test case class whose `build()` sets `opener` (the one with `self.opened`, see line 168):

```python
    def test_the_windows_gateway_link_reaches_the_browser_opener(self):
        self.build(with_window=True)
        self.window.device_page_requested.emit("http://10.219.12.30")
        APP.processEvents()
        self.assertEqual(self.opened, ["http://10.219.12.30"])
        # And it did NOT go looking for the web UI: this is the device's own
        # page, not this client's, so nothing may be launched on its behalf.
        self.assertEqual(self.launched, [])
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `QT_QPA_PLATFORM=offscreen python3 -m unittest tests.test_desktop_tray -v -k gateway`

Expected: FAIL — `AssertionError: [] != ['http://10.219.12.30']`. The signal exists after Task 2 but nothing is connected to it.

- [ ] **Step 3: Wire it**

In `catchfree/desktop/tray.py`, in the window-wiring block, after the `browser_requested` line (line 379), add:

```python
        # The device's own web page, not this client's -- so it goes straight
        # to the opener and never through _open_web, which would find or
        # start a catchfree web server first. The URL was already validated
        # by fleet.gateway_url before any of it became a link.
        window.device_page_requested.connect(
            lambda url: _guard("window-device-page", self._opener, url))
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `QT_QPA_PLATFORM=offscreen python3 -m unittest tests.test_desktop_tray -v`

Expected: PASS, the whole file.

- [ ] **Step 5: Run the full Python suite**

Run: `python3 -m unittest discover -s tests -t . -v`

Expected: PASS. No skips other than the usual ones (no `node`, no PyQt6 — neither applies here).

- [ ] **Step 6: Commit**

```bash
git add catchfree/desktop/tray.py tests/test_desktop_tray.py
git commit -m "Send a Gateway click to the one object allowed to open a browser"
```

---

### Task 4: The same link in the browser UI

**Files:**
- Modify: `catchfree/web/assets/app.js` (add `gatewayUrl` and `factLink` near `fact` at lines 125-146; change `connectionFacts` at lines 728-739)
- Modify: `catchfree/web/assets/style.css` (add a `.facts a` rule after the `.facts dd` rule at line 822)
- Test: `tests/js/render.test.js`

**Interfaces:**
- Consumes: the existing `node(tag, className, text)` helper (line 103) and `fact(label, v)` (line 125).
- Produces: `gatewayUrl(status) -> string` (`""` when there is nothing to open) and `factLink(label, value, url) -> Element`, both file-local.

- [ ] **Step 1: Write the failing tests**

Add to `tests/js/render.test.js`, after `test("the connected card names the device and reads its facts", ...)` (which ends at line 191):

```js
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
```

**Note:** `app.win` is the `node:vm` context `app.js` was run in (`harness.js:496-498`), and that context's global *is* the window object — so every top-level `function` in `app.js` is already a property of it. Nothing needs adding to the harness, and nothing needs exporting from `app.js`: that file has no module system and adding one for a test would be the tail wagging the dog.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `node --test tests/js/render.test.js`

Expected: FAIL — `exactly one fact is a link` gets 0, and `typeof gatewayUrl` is `"undefined"`.

- [ ] **Step 3: Add `gatewayUrl` and `factLink`**

In `catchfree/web/assets/app.js`, immediately after `factList` (which ends at line 146), add:

```js
/* Four dotted decimal octets, and nothing else. Anchored, so a string with
 * anything before or after it -- a scheme, a prefix length, a trailing
 * command -- fails here rather than downstream. */
var IPV4 = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/;

/* http://<the Ewon's VPN address>, or "" when there is nothing to open.
 *
 * The other copy of this rule is gateway_url() in catchfree/desktop/fleet.py,
 * which gets it from ipaddress.IPv4Address; this is the same judgement written
 * out, because the two front ends cannot import each other and the standing
 * risk of having two is that they drift. The leading-zero rejection below is
 * not pedantry: ipaddress refuses "010.0.0.1" and a bare regex would not, and
 * an agreement that only holds for the easy inputs is not an agreement.
 *
 * Everything that is not an address answers "" -- a hostname, an IPv6
 * literal, javascript:..., a string with a space in it, a non-string. The
 * result goes to a browser, so "no link" is the right answer whenever we
 * cannot be sure, and it is the default rather than the exception.
 *
 * Port 80 is implicit. That is eCatcher's own default; it reads the device's
 * real HTTP port only when firewall filtering is level 3 or higher, which
 * would cost an API call this client does not make.
 */
function gatewayUrl(status) {
  var gateway = status && status.gateway;
  if (typeof gateway !== "string") { return ""; }
  var octets = IPV4.exec(gateway);
  if (!octets) { return ""; }
  for (var i = 1; i <= 4; i++) {
    if (octets[i].length > 1 && octets[i].charAt(0) === "0") { return ""; }
    if (Number(octets[i]) > 255) { return ""; }
  }
  return "http://" + gateway;
}

/* A fact whose value opens something. createElement + textContent +
 * setAttribute, never innerHTML -- the rule tests/js/markup.test.js enforces.
 *
 * target=_blank so the device opens beside this UI rather than navigating away
 * from it, and rel="noopener noreferrer" because the page on the other end is
 * a box on a customer's site: noopener keeps it off window.opener, noreferrer
 * stops a Referer naming this loopback server reaching it. server.py already
 * sends Referrer-Policy: no-referrer and this file already strips ?t= out of
 * the address bar on load, so this is the third layer rather than the first --
 * which is the point. That surface does not get a second thing to get wrong.
 */
function factLink(label, value, url) {
  var wrap = document.createElement("div");
  wrap.appendChild(node("dt", null, label));
  var dd = node("dd", null, null);
  var link = node("a", null, value);
  link.setAttribute("href", url);
  link.setAttribute("target", "_blank");
  link.setAttribute("rel", "noopener noreferrer");
  dd.appendChild(link);
  wrap.appendChild(dd);
  return wrap;
}
```

- [ ] **Step 4: Use it in `connectionFacts`**

In `catchfree/web/assets/app.js`, the body of `connectionFacts` (lines 728-739) begins:

```js
function connectionFacts(status, conflicted) {
  var facts = node("dl", "facts");
  facts.appendChild(fact("Gateway", status.gateway));
```

Replace those first three lines with:

```js
function connectionFacts(status, conflicted) {
  var facts = node("dl", "facts");
  // The Ewon's own web interface, when the address is one we can vouch for.
  // Plain text otherwise -- see gatewayUrl.
  var page = gatewayUrl(status);
  facts.appendChild(page ? factLink("Gateway", status.gateway, page)
                         : fact("Gateway", status.gateway));
```

Leave the rest of the function untouched.

- [ ] **Step 5: Style it**

In `catchfree/web/assets/style.css`, after the `.facts dd` rule (ending line 822), add:

```css
/* The one link in the readout: the Ewon's own web page, on the Gateway row.
   Underlined rather than coloured. Colour carries state in this UI -- --state
   is the connection's own -- and a link is not a state, so the affordance is
   the underline and the text stays the colour of the fact it is. The global
   :focus-visible rule gives it a ring for free. */
.facts a { color: inherit; text-decoration: underline; text-underline-offset: 2px; }
.facts a:hover { text-decoration-thickness: 2px; }
```

- [ ] **Step 6: Run the JS tests to verify they pass**

Run: `node --test tests/js/*.test.js`

Expected: PASS, all files — including `markup.test.js`, which is the one that would catch an `innerHTML` slip, and `server.test.js`, which fetches these same assets over the real socket.

- [ ] **Step 7: Run the JS suite from the Python side too**

Run: `python3 -m unittest tests.test_js_frontend -v`

Expected: PASS (or a clean skip if `node` is absent, which it is not here).

- [ ] **Step 8: Look at it in a browser**

Per trap 7, a fresh profile every time — a default or already-running Chromium will serve a stale `app.js` from cache and you will review the old file.

```bash
python3 -m catchfree --backend fake web --no-browser   # backgrounds; prints the URL
chromium --headless=new --user-data-dir=$(mktemp -d) --dump-dom "$URL" | grep -A2 'Gateway'
python3 -m catchfree web --stop
```

Expected: the `Gateway` `<dt>` is followed by a `<dd>` containing `<a href="http://10.219.12.30" target="_blank" rel="noopener noreferrer">10.219.12.30</a>`.

Note: the fake backend is idle until something connects, so the connection card will not be on screen from a cold start. Drive a connect from the page first, or accept that this step only confirms the assets are the ones on disk and rely on Step 6 for the anchor itself.

- [ ] **Step 9: Commit**

```bash
git add catchfree/web/assets/app.js catchfree/web/assets/style.css tests/js/render.test.js
git commit -m "Give the browser's Gateway row the same link, with the flags a browser needs"
```

---

### Task 5: Write it down

The repo's documentation is load-bearing — `CLAUDE.md`'s layout table and trap list are how the next session avoids re-deriving any of this.

**Files:**
- Modify: `CLAUDE.md` (the `catchfree/desktop/fleet.py` row of the layout table)
- Modify: `docs/superpowers/specs/2026-09-17-gateway-http-link-design.md` (the Status line)
- Modify: `README.md` — only if it describes the connection card's fields; check first with `grep -n "Gateway" README.md`

**Interfaces:**
- Consumes: everything built in Tasks 1-4.
- Produces: nothing executable.

- [ ] **Step 1: Update the layout table**

In `CLAUDE.md`, the `catchfree/desktop/fleet.py` row currently ends:

```
the sort keys, the checklist, the recent-id codec. Stdlib only |
```

Make it:

```
the sort keys, the checklist, the recent-id codec, and what the Gateway row links to (`gateway_url`/`connection_links` -- port 80 implicit, a bare IPv4 or no link at all). Stdlib only |
```

- [ ] **Step 2: Note the one markup exception where someone would look for it**

In `CLAUDE.md`, the `catchfree/desktop/window.py` row currently ends:

```
Owns the selection, and therefore the debounce that keeps a device-log fetch to one per site someone stopped on |
```

Make it:

```
Owns the selection, and therefore the debounce that keeps a device-log fetch to one per site someone stopped on. Its `_Facts` is the ONE place in the package that renders markup -- the Gateway row's anchor, built only from an address `fleet.gateway_url` vouched for, escaped anyway, and with `openExternalLinks` off so the click leaves as an intent and the tray opens it |
```

- [ ] **Step 3: Mark the spec implemented**

In `docs/superpowers/specs/2026-09-17-gateway-http-link-design.md`, change:

```
Status: approved, not yet implemented
```

to:

```
Status: implemented 2026-09-17
```

- [ ] **Step 4: Check the README**

Run: `grep -n "Gateway" README.md`

If it documents the connection card's rows, add that the Gateway address is a link to the device's web page on port 80. If it says nothing about them, change nothing — do not invent a section.

- [ ] **Step 5: Run everything, one last time**

```bash
python3 -m unittest discover -s tests -t . -v
node --test tests/js/*.test.js
python3 -m py_compile catchfree.py
```

Expected: all PASS.

- [ ] **Step 6: Commit**

```bash
git add CLAUDE.md docs/superpowers/specs/2026-09-17-gateway-http-link-design.md README.md
git commit -m "Record where the Gateway link's rules live and why markup is allowed there"
```

---

## Not in this plan, deliberately

Each of these was considered and excluded in the spec. Do not add them:

- **Renaming anything.** "VPN address" genuinely means the client's tap address on the card and the device's address in the fleet row detail, and that is worth fixing — but it is not this change, and the user confirmed "Gateway" reads right.
- **A port setting, an https option, or reading the device's real HTTP port.** The last one needs `DeviceServiceInfo`, a new API call; `tests/test_direct_backend.py` pins the exact set `backend.py` makes.
- **Linking the fleet row detail's "VPN address".** Same address, and the row detail is where you look *before* connecting, when there is nothing to open.
- **Touching the CLI.** A terminal emulator makes `http://10.219.12.30` clickable on its own.
- **Touching the tray menu.**

## Live verification

Nothing here touches the protocol layer, so the canary is not strictly required — but the change is only ever visible against a real tunnel, and the address it links to comes from `connectDevice`. If you have an Ewon you may connect to, `./catchfree.py list` remains the cheapest end-to-end check that login and transport are unaffected. Per CLAUDE.md, do **not** call `connectDevice` casually: it disconnects whoever that Talk2M user currently has connected.

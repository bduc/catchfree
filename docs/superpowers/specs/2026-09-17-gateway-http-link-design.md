# The Gateway row becomes a link to the Ewon's web page

Date: 2026-09-17
Status: implemented 2026-09-17
Touches: `catchfree/desktop/fleet.py`, `catchfree/desktop/window.py`, `catchfree/desktop/tray.py`,
`catchfree/web/assets/app.js`, and the four test files listed under "Testing"

## What the user asked for

> In the official eCatcher I can see the IP of the Ewon (on the VPN network), can you also show that
> once connected. […] Gateway indeed it is, can you make a http link of that?

## What is already there

The address was never missing. `Connection.connectDevice` returns `DeviceConnectionInfo.vpnIp` —
the Ewon's address on the VPN — `session.py` keeps it as `self._gateway`, and every front end
already renders it:

| surface | how it reads today |
|---|---|
| `catchfree status` | `connected to MACHINE-042 via 10.219.12.30 dev tap0` |
| `catchfree list` | a `vpn ip` column, filled in only for the connected device |
| Qt connection card | a row labelled **Gateway** (`fleet.connection_rows`) |
| web connection card | the same row (`app.js` `connectionFacts`) |
| tray menu headline | not shown |

So this is not a "show it" change. It is a "make the value you already show do the thing you
actually want with it" change: the user's stated uses are *paste it elsewhere* (already possible —
the Qt label is `TextSelectableByMouse`) and *open the Ewon's web page*, which is what eCatcher
offers and this client does not.

There is a real wart next door, deliberately **out of scope**: "VPN address" means the client's own
tap address on the connection card and the *device's* address in the fleet row detail. Same words,
two subjects. The user confirmed "Gateway" reads right, so nothing here renames anything.

## What eCatcher does, verified in the decompiled source

`gui/pages/ewon/activeConnection/EWONCellBuilder.java` renders the connected Ewon as
`[icon] name — <vpnIp> (<lanIp>) — description`, where the IPs are a `JSelectableLabel` and the
**name** is a `JUrlLabel` pointing at `http://<vpnIp>:<httpPort>`.

`ActiveConnectionTreeModel.java` decides that port:

It starts from 80 and refines that only when the device's firewall filtering level is 3 or
higher: it then takes the first predefined HTTP service among the device's permitted services and
uses the start of that service's first port range, or no port at all if there is no such service.

Port 80 unless the device's firewall filtering level is 3 or higher, and **no link at all** when
filtering is that tight and no HTTP service is permitted.

We take the default and not the refinement: `http://<gateway>`, port implicit. Reading the real port
would mean a new `DeviceServiceInfo` call threaded through backend, daemon, bridge and both front
ends, and `tests/test_direct_backend.py` pins the exact set of API calls `backend.py` makes for
good reasons. The cost of skipping it is stated under "Known limitation".

## The design

### 1. The decision, twice, in the two stdlib layers

There is no module both `fleet.py` and `app.js` can import, and the repo already lives with that:
the fleet-row rules exist in both files with comments naming each other. This follows the same
pattern.

`catchfree/desktop/fleet.py` gains:

```python
def gateway_url(status):
    """http://<the Ewon's VPN address>, or None when there is nothing to link."""
```

It returns `None` for an idle session, an absent gateway, and — the part that matters — for any
string that is not a bare IPv4 literal, judged by `ipaddress.IPv4Address`. That module is already
imported by `display.py`, `vpn.py` and `session.py`, so this adds no dependency.

`app.js` gets the same rule as a dotted-quad check, with a comment pointing at `fleet.py` as the
other copy of it.

`connection_rows` keeps its current signature and its current output. The URL is a second,
independent reading of the same status, so every existing assertion in `test_desktop_fleet.py`
about those `(label, value)` pairs stays true and stays passing.

**No link is the safe outcome for every input that is not obviously an address.** A hostname, an
IPv6 literal, `javascript:alert(1)`, a string with a space in it: all render exactly as they do
today, as text.

### 2. Qt: the markup exception, and who opens the browser

Every value label in that card goes through `window._plain()` — `TextFormat.PlainText` — because
the card carries device names, site descriptions and fault text that this process did not write.
A link needs the rich-text engine, so this is **one narrow, documented exception**: the anchor is
built by us, from a string that has already passed `IPv4Address`, and both the `href` and the
visible text are that validated string. Nothing that came off the wire reaches the rich-text engine.

`_Facts.set_pairs(pairs, links=None)` — `links` maps a label to a URL. A row named there renders as
an anchor; every other row is untouched. A row reverts to plain when the link goes away, which is
what disconnecting does.

- Interaction flags become `TextSelectableByMouse | LinksAccessibleByMouse`, so dragging still
  selects the address to copy and the cursor still becomes a hand over the link.
- The colour is the palette's `Link` role, so it follows the colour scheme like everything else in
  this window. No hex value: it would be wrong on one of the two schemes.

Reverting to plain needed one thing this design did not anticipate: on an idle session the card's
readout is **hidden, not re-rendered**, so `set_pairs` never runs and the anchor would outlive the
tunnel. `_Facts` therefore gained a `clear()`, called where `_TrafficGraph.clear()` already is and
for the same stated reason — a hidden anchor is still an anchor, and nothing that makes the readout
visible again should be able to show the last customer's site.

`openExternalLinks` stays **False**. `linkActivated` is wired to a new window signal, and `tray.py`
routes it to `self._opener`:

```python
device_page_requested = pyqtSignal(object)   # the URL, already validated
```

named against the `browser_requested` that already exists for "Open catchfree" — that one opens
*this client's* web UI, this one opens *the device's* page. `tray.py` already holds
`self._opener = opener or webbrowser.open`, injected precisely so tests never launch anything, and
`window.py` is documented as holding no session and emitting intents back. Both facts point the
same way.

`setOpenExternalLinks(True)` was considered and rejected. It is one line and Qt does everything —
including launching a real browser on the developer's desktop the first time
`tests/test_desktop_window.py` activates that link. That is the same class of hazard as trap 11.

### 3. Web: the same link, with the flags a browser needs

`connectionFacts()` uses a `factLink(label, text, url)` helper built with `createElement("a")`,
`textContent` and `href` — never `innerHTML`, so the rule `tests/js/markup.test.js` enforces still
holds. The anchor carries:

- `target="_blank"` — the Ewon opens beside the catchfree UI rather than navigating away from it.
- `rel="noopener noreferrer"` — `noopener` keeps the Ewon's page off `window.opener`; `noreferrer`
  stops a `Referer` naming the loopback server. The server already sends
  `Referrer-Policy: no-referrer` on every response and `app.js` already strips `?t=` out of the
  address bar on load, so this is the third layer rather than the first — but trap 8's rule is that
  this surface does not get a second thing to get wrong, and a link is cheap to get right once.

The CSP is unaffected: `default-src 'self'; … form-action 'none'` does not constrain top-level
`<a href>` navigation, and the page is served over http, so there is no mixed-content block.

### 4. What does not change

- The label stays **Gateway**.
- The fleet row detail's "VPN address" stays plain text. It is the same address; linking it in two
  places is noise, and the row detail is where you look *before* connecting, when there is nothing
  to open.
- No port setting, no scheme setting, no https.
- The CLI is untouched. A terminal emulator makes `http://10.219.12.30` clickable on its own.
- The tray menu headline is untouched.

## Known limitation, stated rather than hidden

If the Ewon's firewall blocks HTTP, or it serves its web interface on a port other than 80, the link
leads to a browser error page. eCatcher hides the link in the first case because it reads the
device's permitted services; we do not fetch those (see above). This is a wrong-looking link, never
a wrong action: it can only ever open a browser at an address on the tunnel that is already up.

## Testing

| file | what it proves | needs Qt |
|---|---|---|
| `tests/test_desktop_fleet.py` | `gateway_url` for connected / idle / missing, and that a hostname, an IPv6 literal, `javascript:…` and junk each yield `None` | no |
| `tests/test_desktop_window.py` | the Gateway row is a link when connected and plain when idle; `openExternalLinks` is False; activating it emits `device_page_requested` with the URL and opens nothing | yes, offscreen |
| `tests/test_desktop_tray.py` | the window's signal reaches the injected `_opener` | yes, offscreen |
| `tests/js/` | the anchor's `href`, `target` and `rel`; a non-IPv4 gateway renders as text with no anchor at all | no (node) |

The two Qt files already skip whole when PyQt6 is absent and already force
`QT_QPA_PLATFORM=offscreen`, so nothing appears on anyone's desktop (trap 11).

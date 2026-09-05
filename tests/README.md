# Tests

```bash
python3 -m unittest discover -s tests -t . -v
```

Standard library only, no network, no root, no Talk2M account. Every test that would otherwise reach
the API, openvpn or the route table uses an injected fake — see `ConnectSession`'s `tunnel_starter`
and `route_applier` arguments, and `catchfree.backend.FakeBackend`.

What is deliberately not covered here, because only production can answer it: that the XML-RPC
transport, the login call and the fault codes still match what HMS serves. `./catchfree.py list`
is that check.

## The front end

```bash
node --test tests/js/*.test.js
```

`tests/js/` covers `catchfree/gui/web/`, under the same rules the Python lives under: no npm, no
`package.json`, no third-party dependency — node's built-in test runner over a hand-cut DOM
(`dom.js`) and a loader (`harness.js`) that parses the real `index.html` and runs the real `app.js`
in a `node:vm` context. Two fixtures carry most of the weight:

- a **fake clock** (`clock.tick(ms)`), because the stats poll and the uptime counter are 1 Hz
  intervals and a test must not wait on wall time for them;
- a bridge whose **`snapshot()` can be held open** (`bridge.hold()` / `.release()`). That is not a
  contrivance: `ServiceBackend` has one socket and `daemon.py` serves one request per connection at
  a time, so a `snapshot()` issued during a connect gets no answer until the connect returns. Under
  `--backend fake` it is instant and the difference is invisible, which is exactly how a bug lived
  there — see `connecting.test.js`.

`tests/test_js_frontend.py` runs the same suite from the Python one and skips when `node` is missing;
the Python suite stays runnable on a bare box.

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

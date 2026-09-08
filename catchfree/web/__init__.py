"""The browser front end: a loopback HTTP server and the page it serves.

Standard library only, like the rest of catchfree. It used to be the one part
of the project allowed a third-party import (pywebview); `http.server` and the
user's own browser replaced that, which is why there is no dependency
boundary here any more.

`catchfree/bridge.py` (one level up, shared with any other front end) holds
every decision the GUI makes and knows nothing about HTTP; `server.py` here
gives it a wire and owns the security model that comes with having one.
`assets/` is the page: no build step, no npm, no framework.
"""

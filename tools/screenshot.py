#!/usr/bin/env python3
"""Screenshot the GUI in each state, for visual review.

Runs against the static assets in a plain browser using mock-bridge.js -- no
pywebview, no display server, no account, no daemon, no network. Not shipped;
a development tool, and the visual verification instrument for every GUI task.

    python3 tools/screenshot.py               # every state, both themes, both sizes
    python3 tools/screenshot.py connected     # just one

Needs the `playwright` Python package and its chromium build, neither of which
belongs in the system interpreter -- this project ships stdlib-only and runs
part of itself as root. Install them in a virtualenv:

    python3 -m venv .venv && .venv/bin/pip install playwright
    .venv/bin/playwright install chromium
    .venv/bin/python tools/screenshot.py
"""
import json
import os
import sys

OUT = "/tmp/catchfree-shots"

# Must stay a subset of window.__mock.states in mock-bridge.js.
STATES = ["login", "login-error", "login-2fa", "idle", "connecting", "connected",
          "conflict", "failed", "search", "logs", "settings", "blocked"]

# The floor the design has to stay legible at, and the size it has to fill
# without looking stretched.
SIZES = [(900, 600), (1400, 900)]

SETTLE_MS = 400   # long enough for the mock's staged events and the transitions


def main():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("error: the playwright package is not installed.\n"
              "It is a development dependency and must not go in the system\n"
              "interpreter -- catchfree ships stdlib-only and runs as root.\n\n"
              "    python3 -m venv .venv && .venv/bin/pip install playwright\n"
              "    .venv/bin/playwright install chromium\n"
              "    .venv/bin/python tools/screenshot.py\n", file=sys.stderr)
        return 2

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
    # ?mock=1 is what loads mock-bridge.js at all: index.html does not
    # reference it, and app.js fetches it only for a URL that asks. Without
    # this the page comes up with no bridge and waits forever for pywebview.
    # That is the point -- the fixture is opt-in, and only a development tool
    # like this one (or a hand-typed URL) can opt in. See app.js's
    # fixtureRequested().
    url = ("file://" + os.path.join(root, "catchfree", "gui", "web", "index.html")
           + "?mock=1")
    os.makedirs(OUT, exist_ok=True)

    wanted = sys.argv[1:] or STATES
    unknown = [state for state in wanted if state not in STATES]
    if unknown:
        print("error: unknown state(s): %s\nknown: %s"
              % (", ".join(unknown), ", ".join(STATES)), file=sys.stderr)
        return 2

    with sync_playwright() as play:
        browser = play.chromium.launch()
        for width, height in SIZES:
            page = browser.new_page(viewport={"width": width, "height": height})
            for scheme in ("dark", "light"):
                page.emulate_media(color_scheme=scheme)
                for state in wanted:
                    # Reload per state: every pose starts from a clean page, so
                    # one state can never leak into the next one's screenshot.
                    page.goto(url)
                    page.wait_for_function("window.__mock !== undefined")
                    page.evaluate("window.__mock.setState(%s)" % json.dumps(state))
                    page.wait_for_timeout(SETTLE_MS)
                    name = "%s-%s-%dx%d.png" % (state, scheme, width, height)
                    page.screenshot(path=os.path.join(OUT, name))
                    print(os.path.join(OUT, name))
            page.close()
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

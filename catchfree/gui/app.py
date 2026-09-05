"""The pywebview shell.

Deliberately thin: it owns a window and a `Bridge`, and nothing else. Every
decision the GUI makes lives in `bridge.py`, which has no webview import, so
the logic stays testable without a display.

This is the only module in catchfree permitted a third-party import, and
every one of those imports lives inside the function that needs it, never at
module scope. That is what lets `catchfree/cli.py` import this module (to
reach `check()` for `catchfree gui --check`) on a bare server with no desktop
packages installed at all: `import catchfree.gui.app` must succeed there, and
does, because nothing above actually runs until `run()` or `check()` is
called, and `check()` itself only *probes* for pywebview/GTK (via
`importlib.util.find_spec`, which looks a module up without executing it) --
it never imports either unless they are already confirmed present.
"""

import importlib.util
import json
import os

from .. import deps
from .bridge import Bridge

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# The exact commands the two failure modes need, named once so check(), the
# in-run() fallback, and the tests all quote the same text.
_PYWEBVIEW_NAME = "pywebview (the Python package)"
_PYWEBVIEW_FIX = ("python3 -m venv --system-site-packages .venv-gui && "
                  ".venv-gui/bin/pip install -r requirements-gui.txt")
_WEBKIT_NAME = "a GTK WebKit runtime (gir1.2-webkit2-4.1)"
_WEBKIT_FIX = "sudo apt install gir1.2-webkit2-4.1"


class GuiUnavailable(Exception):
    """The GUI cannot run. str(exc) is already a complete, actionable message.

    Raised instead of letting whatever pywebview/GTK actually threw escape --
    an unhandled exception here would be a Python traceback in front of
    someone who very likely has no terminal open, on a webview process that
    was supposed to be the friendly option. cli.py's cmd_gui is the only
    catcher this needs; it prints str(exc) and exits non-zero.
    """


def _check_pywebview_importable():
    """Whether the pywebview package can be imported, without importing it.

    `importlib.util.find_spec` looks the module up on sys.path without
    executing it, so this stays a probe rather than an import -- the same
    reason `check()` can run at argument-parsing time, before any command
    has decided the GUI is even wanted.
    """
    try:
        return importlib.util.find_spec("webview") is not None
    except Exception:
        # A broken or half-installed package can make find_spec itself raise
        # instead of returning None (seen for namespace packages with a
        # corrupt __path__). Either way the package is not usable, and this
        # function's contract is "never raise, just answer".
        return False


def _check_webkit_runtime():
    """Whether a GTK WebKit binding pywebview can drive is importable.

    This is the cheap pre-flight for failure mode 2: pywebview imports fine
    but `webview.start()` fails at runtime with a pywebview-internal error
    that never names `gir1.2-webkit2-4.1`. Probing for the same
    `gi.repository.WebKit2` import pywebview itself needs, ahead of time,
    turns that into an actionable message before a window is even attempted.

    Only this one Linux backend (GTK/WebKit) is probed, because it is the one
    this project ships advice for (see requirements-gui.txt and the apt
    command above). pywebview can also run on a Qt/QtWebEngine stack; a
    machine that only has that one still gets a truthful "no GTK WebKit"
    answer and a working fix for the overwhelmingly common case, even though
    it is not the only one a person could theoretically install instead.
    """
    if importlib.util.find_spec("gi") is None:
        return False
    try:
        import gi
        gi.require_version("WebKit2", "4.1")
        from gi.repository import WebKit2  # noqa: F401
    except Exception:
        # gi.require_version raises ValueError when the typelib is missing
        # (the exact state of this project's own dev machine); the import
        # itself can raise ImportError. Both, and anything else a half-built
        # GI stack throws, mean the same thing here: not usable.
        return False
    return True


def check():
    """The GUI's dependency report: a list of deps.requirement() dicts. Never raises."""
    return [
        deps.requirement(_PYWEBVIEW_NAME, _check_pywebview_importable(), _PYWEBVIEW_FIX),
        deps.requirement(_WEBKIT_NAME, _check_webkit_runtime(), _WEBKIT_FIX),
    ]


def format_check():
    """check()'s report as (all_ok, text) -- what `catchfree gui --check` prints."""
    return deps.format_report(check())


def _dispatch_to_window(window_holder, event):
    """Push one event into the page via evaluate_js. Never raises.

    A standalone function rather than a closure written inline in run(), so
    it can be unit-tested directly -- with a plain dict and a mock window --
    instead of needing a real webview window or a race against Bridge's own
    event-pump thread.

    `window_holder` is a single-key dict (`{"window": ...}`) rather than a
    plain variable because run() has to hand this callback to Bridge()
    *before* webview.create_window() returns a window to put in it; a mutable
    container is what lets run() fill that in afterwards and have this
    function see the update.

    `evaluate_js` can block, and the window can vanish out from under it (the
    user closed it while an event was in flight) -- both degrade the same
    way here: nothing to push to, so push nothing, and never let that surface
    as an exception on Bridge's event-pump thread, which has nothing to do
    with the error and nowhere to show it.
    """
    window = window_holder.get("window")
    if window is None:
        return
    try:
        window.evaluate_js("window.catchfreeEvent(%s)" % json.dumps(event))
    except Exception:
        pass


def run(backend, debug=False):
    """Open the pywebview window against `backend`. Raises GuiUnavailable, never a traceback."""
    requirements = check()
    missing = deps.explain_missing(requirements)
    if missing:
        raise GuiUnavailable(missing)

    try:
        import webview          # third-party; only reachable once check() passed
    except ImportError as exc:
        # Defensive, not expected: check() just said this would work. A
        # stale sys.path, or a package removed between the check and here,
        # could still disagree with it -- and this has to degrade exactly
        # like check() finding it missing, not with a traceback.
        raise GuiUnavailable(deps.explain_missing(
            [deps.requirement(_PYWEBVIEW_NAME, False, _PYWEBVIEW_FIX)])) from exc

    window_holder = {}
    bridge = Bridge(backend, on_event=lambda event: _dispatch_to_window(window_holder, event))
    try:
        window = webview.create_window(
            "catchfree",
            os.path.join(WEB, "index.html"),
            js_api=bridge,
            width=1100, height=760, min_size=(900, 600),
            background_color="#12141a",
        )
        window_holder["window"] = window
        webview.start(debug=debug)
    except Exception as exc:
        # Last-resort catch: the cheap pre-flight above covers the known,
        # common case (no GTK WebKit typelib), but this is the only place a
        # toolkit failure this project has not seen yet would ever surface.
        # Whatever it is, it must not reach the caller as a bare traceback --
        # that is the one hard rule this module exists to keep.
        raise GuiUnavailable(
            "pywebview could not open a window: %s\n"
            "  run `catchfree gui --check` for a full report, or try "
            "`%s` if that says everything is fine" % (exc, _WEBKIT_FIX)) from exc
    finally:
        bridge.close()

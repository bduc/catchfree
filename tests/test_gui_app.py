"""catchfree/gui/app.py: the pywebview shell.

This module is the one place in catchfree allowed a third-party import, and
every one of those imports lives inside a function -- never at module scope
-- specifically so that importing catchfree.gui.app itself can never fail on
a machine with no desktop packages installed at all. This file's own
successful collection is part of that proof: this dev machine genuinely has
no pywebview installed (see task-11-report.md), so if app.py had an eager
`import webview` at module scope, every test below would fail to even load,
not just the ones that exercise it.

The two failure modes the task cares about -- pywebview not installed, and
pywebview installed but no GTK WebKit runtime -- are exercised here by
patching the two cheap probe functions (_check_pywebview_importable,
_check_webkit_runtime) and, for run()'s own defensive fallback, by patching
sys.modules directly. Nothing here uninstalls or installs anything.
"""

import json
import sys
import types
import unittest
from unittest import mock

from catchfree.backend import FakeBackend
from catchfree.gui import app as gui_app
from catchfree.gui.bridge import Bridge


class _ReleaseTrackingBackend(FakeBackend):
    """A FakeBackend that records whether release() ran.

    run()'s contract is "Bridge.close() -- and so backend.release() -- runs
    on the way out, in a finally" (see the task brief and Bridge's own
    docstring); this is how the tests below check that held even when run()
    fails before or during webview.start().
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.released = False

    def release(self):
        self.released = True
        super().release()


def _fake_webview(create_window=None, start=None):
    """A minimal stand-in for the `webview` module, installed via sys.modules.

    `import webview` inside run() resolves against sys.modules like any other
    import, so a plain types.ModuleType with just the two attributes run()
    actually touches (create_window, start) is enough to drive it end to end
    without the real package -- or a display -- being present.
    """
    module = types.ModuleType("webview")
    module.create_window = create_window or (lambda *a, **kw: mock.Mock())
    module.start = start or (lambda **kw: None)
    return module


def _event(message="hi"):
    return {"step": "log", "status": "ok", "message": message, "detail": ""}


class RealProbeTests(unittest.TestCase):
    """The two probes for real, against whatever this machine actually has.

    Deliberately not asserting True or False -- a machine with pywebview and
    gir1.2-webkit2-4.1 installed should pass these too. What both probes must
    never do, on any machine, is raise: they exist to be called speculatively
    (by check(), before anything has decided the GUI is even wanted), and a
    half-broken GI stack or a corrupt install must degrade to "not
    available", not an exception out of a report that is supposed to explain
    exactly that kind of breakage.
    """

    def test_pywebview_probe_returns_a_bool(self):
        self.assertIsInstance(gui_app._check_pywebview_importable(), bool)

    def test_webkit_probe_returns_a_bool(self):
        self.assertIsInstance(gui_app._check_webkit_runtime(), bool)


class CheckTests(unittest.TestCase):
    """check() -- the dependency report, before run() ever tries to act on it."""

    def test_both_missing(self):
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=False), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=False):
            reqs = gui_app.check()
        self.assertEqual([r["ok"] for r in reqs], [False, False])

    def test_toolkit_missing_only(self):
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=False):
            reqs = gui_app.check()
        self.assertEqual([r["ok"] for r in reqs], [True, False])

    def test_everything_available(self):
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=True):
            reqs = gui_app.check()
        self.assertTrue(all(r["ok"] for r in reqs))

    def test_format_check_names_the_apt_and_pip_fixes_when_missing(self):
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=False), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=False):
            ok, text = gui_app.format_check()
        self.assertFalse(ok)
        self.assertIn("requirements-gui.txt", text)
        self.assertIn("gir1.2-webkit2-4.1", text)

    def test_format_check_all_ok(self):
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=True):
            ok, text = gui_app.format_check()
        self.assertTrue(ok)
        self.assertIn("ready", text)


class RunDependencyTests(unittest.TestCase):
    """run()'s handling of the two failure modes, and its cleanup contract."""

    def test_raises_gui_unavailable_when_pywebview_is_not_installed(self):
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=False), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=False):
            with self.assertRaises(gui_app.GuiUnavailable) as caught:
                gui_app.run(FakeBackend())
        self.assertIn("requirements-gui.txt", str(caught.exception))

    def test_raises_gui_unavailable_when_only_the_toolkit_is_missing(self):
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=False):
            with self.assertRaises(gui_app.GuiUnavailable) as caught:
                gui_app.run(FakeBackend())
        message = str(caught.exception)
        self.assertIn("gir1.2-webkit2-4.1", message)
        # Only the actually-missing piece is named -- pywebview itself is
        # fine in this scenario, so its pip-install fix must not appear.
        self.assertNotIn("requirements-gui.txt", message)

    def test_never_lets_an_import_disagreeing_with_check_escape_as_a_traceback(self):
        # check() says pywebview is importable, but the real `import webview`
        # still fails -- sys.modules[name] = None is the documented way to
        # force ImportError deterministically, standing in for "removed
        # between the check and here" without needing that to really happen.
        backend = _ReleaseTrackingBackend()
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=True), \
             mock.patch.dict(sys.modules, {"webview": None}):
            with self.assertRaises(gui_app.GuiUnavailable) as caught:
                gui_app.run(backend)
        self.assertIn("requirements-gui.txt", str(caught.exception))
        # Bailed out before ever building a Bridge, so there is nothing for
        # run() itself to release -- that is cmd_gui's job on this path (see
        # test_cli.py's GuiSubcommandTests).
        self.assertFalse(backend.released)

    def test_wraps_a_webview_start_failure_and_still_releases_the_backend(self):
        backend = _ReleaseTrackingBackend()
        fake = _fake_webview(start=mock.Mock(side_effect=RuntimeError("no display")))
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=True), \
             mock.patch.dict(sys.modules, {"webview": fake}):
            with self.assertRaises(gui_app.GuiUnavailable) as caught:
                gui_app.run(backend)
        message = str(caught.exception)
        self.assertIn("no display", message)
        self.assertIn("--check", message)
        self.assertTrue(backend.released, "bridge.close() must run in a finally")

    def test_a_clean_start_and_stop_releases_the_backend_via_bridge_close(self):
        backend = _ReleaseTrackingBackend()
        fake = _fake_webview(start=mock.Mock(return_value=None))
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=True), \
             mock.patch.dict(sys.modules, {"webview": fake}):
            gui_app.run(backend, debug=True)
        fake.start.assert_called_once_with(debug=True)
        self.assertTrue(backend.released)

    def test_js_api_passed_to_create_window_is_a_bridge_over_this_backend(self):
        backend = FakeBackend()
        captured = {}

        def create_window(title, path, js_api=None, **kw):
            captured["js_api"] = js_api
            return mock.Mock()

        fake = _fake_webview(create_window=create_window)
        with mock.patch.object(gui_app, "_check_pywebview_importable", return_value=True), \
             mock.patch.object(gui_app, "_check_webkit_runtime", return_value=True), \
             mock.patch.dict(sys.modules, {"webview": fake}):
            gui_app.run(backend)
        self.assertIsInstance(captured["js_api"], Bridge)
        self.assertEqual(captured["js_api"].snapshot()["backendKind"], "FakeBackend")


class DispatchToWindowTests(unittest.TestCase):
    """_dispatch_to_window: the on_event callback's actual body, tested directly.

    Pulled out of run() as its own function precisely so this does not need a
    real webview window, a display, or a race against Bridge's own event-pump
    thread to exercise -- a plain dict and a mock are enough.
    """

    def test_does_nothing_when_no_window_has_been_assigned_yet(self):
        gui_app._dispatch_to_window({}, _event())  # must not raise

    def test_calls_evaluate_js_with_the_event_as_json(self):
        window = mock.Mock()
        event = _event("connecting")
        gui_app._dispatch_to_window({"window": window}, event)
        window.evaluate_js.assert_called_once()
        (script,), _kwargs = window.evaluate_js.call_args
        self.assertTrue(script.startswith("window.catchfreeEvent("))
        self.assertIn(json.dumps(event), script)

    def test_swallows_a_dead_window(self):
        window = mock.Mock()
        window.evaluate_js.side_effect = RuntimeError("window is gone")
        gui_app._dispatch_to_window({"window": window}, _event())  # must not raise


if __name__ == "__main__":
    unittest.main()
